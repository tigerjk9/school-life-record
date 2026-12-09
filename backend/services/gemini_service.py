"""Google Gemini 호출 래퍼."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import google.generativeai as genai
from google.api_core import exceptions as gexc


logger = logging.getLogger(__name__)


# 권장 기본 모델 — 모델 목록 맨 앞에 둔다.
RECOMMENDED_MODEL = "gemini-3.5-flash-lite"
# generateContent 를 지원해도 기록 점검(텍스트 JSON)에 맞지 않는 계열
_EXCLUDED_MODEL_WORDS = ("embedding", "tts", "image", "aqa")

# 한 번의 Gemini 호출 제한 시간(초). SDK 기본 재시도는 끄고 이 모듈이 직접 재시도한다.
CALL_TIMEOUT_SEC = 60
CONNECT_TIMEOUT_SEC = 15


class GeminiError(Exception):
    """사용자에게 보여 줄 한국어 메시지와 분류를 가진 Gemini 오류.

    kind: auth(키·권한) | model(모델 없음) | quota(사용량 초과) | network(연결·시간 초과) | response(응답 이상)
    fatal: True 면 같은 키·모델로 다시 해도 실패하므로 점검을 즉시 멈춘다.
    """

    def __init__(self, kind: str, message: str, *, fatal: bool = False, detail: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.fatal = fatal
        self.detail = detail


def classify_error(e: BaseException) -> GeminiError:
    """SDK·네트워크 예외를 한국어 안내로 바꾼다 (원문은 detail 에만 담아 로그용으로)."""
    if isinstance(e, GeminiError):
        return e
    raw = str(e)
    low = raw.lower()
    if isinstance(e, (gexc.Unauthenticated, gexc.PermissionDenied)) or (
        isinstance(e, gexc.InvalidArgument) and ("api key" in low or "api_key" in low)
    ):
        return GeminiError(
            "auth",
            "API 키가 올바르지 않거나 이 키로 Gemini를 쓸 권한이 없습니다. "
            "Google AI Studio에서 키를 확인한 뒤 다시 연결해 주세요.",
            fatal=True, detail=raw,
        )
    if isinstance(e, gexc.NotFound):
        return GeminiError(
            "model",
            "선택한 모델을 쓸 수 없습니다(종료되었거나 이 키에서 지원하지 않음). 다른 모델을 골라 주세요.",
            fatal=True, detail=raw,
        )
    if isinstance(e, gexc.ResourceExhausted) or "quota" in low or "429" in low:
        return GeminiError(
            "quota",
            "Gemini 사용량 한도를 넘었습니다. 잠시 뒤 다시 시도하거나 배치 크기를 줄여 주세요.",
            detail=raw,
        )
    if isinstance(e, (gexc.ServiceUnavailable, gexc.DeadlineExceeded, gexc.RetryError,
                      asyncio.TimeoutError, TimeoutError, ConnectionError)) or "timeout" in low:
        return GeminiError(
            "network",
            "Gemini 서버에 연결하지 못했거나 응답이 너무 늦습니다. "
            "인터넷 연결이나 학교 방화벽(프록시) 설정을 확인해 주세요.",
            detail=raw,
        )
    return GeminiError(
        "response",
        "Gemini 응답을 해석하지 못했습니다.",
        detail=raw,
    )


def _model_sort_key(name: str) -> tuple[int, str]:
    short = name.removeprefix("models/")
    if short == RECOMMENDED_MODEL:
        return (0, "")
    if short.startswith(RECOMMENDED_MODEL):
        return (1, short)
    return (2, "")


async def connect_and_list_models(api_key: str) -> list[str]:
    """API 키 검증 + 사용 가능한 generateContent 모델 목록 반환.

    실패하면 GeminiError(한국어 메시지)를 던진다.
    """
    genai.configure(api_key=api_key)
    try:
        models = await asyncio.wait_for(
            asyncio.to_thread(lambda: list(genai.list_models(
                request_options={"timeout": CONNECT_TIMEOUT_SEC, "retry": None},
            ))),
            timeout=CONNECT_TIMEOUT_SEC + 5,
        )
    except Exception as e:
        raise classify_error(e) from e
    out: list[str] = []
    for m in models:
        name = getattr(m, "name", "") or ""
        methods = getattr(m, "supported_generation_methods", []) or []
        if "generateContent" not in methods:
            continue
        short = name.removeprefix("models/")
        if not short.startswith("gemini-"):
            continue
        if any(w in short for w in _EXCLUDED_MODEL_WORDS):
            continue
        out.append(name)
    # 권장 모델을 맨 앞에, 나머지는 최신 버전이 위로 오도록 역순 정렬
    out.sort(reverse=True)
    out.sort(key=_model_sort_key)
    return out


async def inspect_batch(
    api_key: str,
    model_name: str,
    system_prompt: str,
    records: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """한 배치(records)를 Gemini 로 점검하여 JSON 결과 리스트 반환.

    각 record 는 최소 다음 키를 가진다:
        - record_id (int): 호출자 측 식별자
        - area (str)
        - content (str)
        - subject (str | None)
    """
    genai.configure(api_key=api_key)

    # 모델명은 'models/' prefix 가 있을 수 있음 → 그대로 전달 가능.
    model = genai.GenerativeModel(
        model_name=model_name,
        system_instruction=system_prompt,
    )

    records_text_parts = []
    for r in records:
        subject = r.get("subject") or ""
        records_text_parts.append(
            f"[ID:{r['record_id']}|영역:{r['area']}|과목:{subject}]\n{r['content']}"
        )
    records_text = "\n\n".join(records_text_parts)

    user_prompt = (
        f"다음 {len(records)}개 기록을 검토하고 JSON 배열로만 응답하세요.\n"
        f"각 항목은 record_id, violation(true/false), category, reason, evidence, suggested_text 키를 가집니다.\n"
        f"- evidence: 위반으로 판단된 원문 발췌 (없으면 null)\n"
        f"- suggested_text: 위반 부분의 수정 제안 문장 (없으면 null)\n\n"
        f"{records_text}\n\n"
        '응답 형식 예시:\n'
        '[{"record_id": 1, "violation": true, "category": "기관명 명시", '
        '"reason": "특정 기업명 직접 기재", "evidence": "...삼성전자...", '
        '"suggested_text": "특정 기업과 협력하여 프로젝트를 진행함"}]'
    )

    last_err: GeminiError | None = None
    for attempt in range(3):
        try:
            response = await asyncio.wait_for(
                asyncio.to_thread(
                    model.generate_content,
                    user_prompt,
                    generation_config=genai.GenerationConfig(
                        response_mime_type="application/json",
                        temperature=0.1,
                    ),
                    request_options={"timeout": CALL_TIMEOUT_SEC, "retry": None},
                ),
                timeout=CALL_TIMEOUT_SEC + 10,
            )
            text = getattr(response, "text", None)
            if text is None:
                # 일부 SDK 버전 fallback
                try:
                    text = response.candidates[0].content.parts[0].text
                except Exception:
                    text = ""
            text = (text or "").strip()
            if not text:
                raise ValueError("Gemini 응답이 비어 있습니다")
            parsed = json.loads(text)
            if isinstance(parsed, dict) and "results" in parsed:
                parsed = parsed["results"]
            if not isinstance(parsed, list):
                raise ValueError(f"예상치 못한 응답 구조: {type(parsed).__name__}")
            return parsed
        except Exception as e:
            err = classify_error(e)
            last_err = err
            if err.fatal:
                # 키·권한·모델 오류는 다시 해도 같으므로 재시도하지 않는다.
                logger.warning("[gemini] 배치 호출 중단(%s): %s", err.kind, err.detail or e)
                raise err from e
            wait = 2 ** attempt
            logger.warning(
                "[gemini] 배치 호출 실패 (attempt %d/3, %s): %s (재시도 %ds)",
                attempt + 1, err.kind, err.detail or e, wait,
            )
            if attempt == 2:
                break
            await asyncio.sleep(wait)
    assert last_err is not None
    raise last_err
