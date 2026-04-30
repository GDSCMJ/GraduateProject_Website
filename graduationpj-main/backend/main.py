import os
import torch
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any
from transformers import AutoTokenizer, AutoModelForCausalLM
from peft import PeftModel

# ======================================
# 경로 설정
# ======================================
BASE_MODEL = r"C:\Users\admin\Desktop\project\gemma-3-4b-it"
LORA_MODEL = r"C:\Users\admin\Desktop\project\outputs\gemma3_sft_lora_v4\checkpoint-6250"

# ======================================
# 모델 로드 (lifespan)
# ======================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    print("Loading tokenizer...")
    tokenizer = AutoTokenizer.from_pretrained(BASE_MODEL)

    print("Loading base model...")
    base_model = AutoModelForCausalLM.from_pretrained(
        BASE_MODEL,
        dtype=torch.bfloat16,
        device_map="auto",
    )

    # ★ pad_token을 새로 추가 — 0(CUDA 금지)도 eos(즉시종료)도 아닌 전용 토큰 사용
    tokenizer.add_special_tokens({"pad_token": "<pad>"})
    base_model.resize_token_embeddings(len(tokenizer))
    print(f"pad_token_id = {tokenizer.pad_token_id}")

    print("Loading LoRA adapter...")
    model = PeftModel.from_pretrained(base_model, LORA_MODEL)
    model.eval()

    app.state.model     = model
    app.state.tokenizer = tokenizer
    print("✅ Gemma LoRA model loaded")

    yield

    del app.state.model
    del app.state.tokenizer
    torch.cuda.empty_cache()
    print("Model unloaded.")
# ======================================
# FastAPI 앱
# ======================================
app = FastAPI(lifespan=lifespan)

_origins = os.getenv("ALLOWED_ORIGINS", "http://localhost:5173").strip().split(",")
_origins = [o.strip() for o in _origins if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# ======================================
# 스키마
# ======================================
class FeedbackRequest(BaseModel):
    body:  str           = Field(..., description="사용자 글 본문")
    title: Optional[str] = None
    grade: Optional[int] = Field(default=None, ge=1, le=6)

class FeedbackResponse(BaseModel):
    score:         int            = Field(..., ge=0, le=100)
    goodPoints:    List[str]
    improvePoints: List[str]
    meta:          Dict[str, Any] = {}
# ======================================
# 모델 추론
# ======================================
def run_model(text: str) -> str:
    tokenizer = app.state.tokenizer
    model     = app.state.model

    msgs   = [{"role": "user", "content": f"아이의 글을 다듬어줘.\n\n{text}"}]
    prompt = tokenizer.apply_chat_template(
        msgs,
        tokenize=False,
        add_generation_prompt=True,
    )

    inputs = tokenizer(
        prompt,
        return_tensors="pt",
        truncation=True,
        max_length=512,
        add_special_tokens=False,  # apply_chat_template이 이미 bos 포함
    )
    inputs.pop("token_type_ids", None)

    input_ids      = inputs["input_ids"].to(model.device)
    attention_mask = inputs["attention_mask"].to(model.device)
    prompt_len     = input_ids.shape[1]

    with torch.no_grad():
        outputs = model.generate(
            input_ids=input_ids,
            attention_mask=attention_mask,
            max_new_tokens=200,
            do_sample=False,
            repetition_penalty=1.2,
            pad_token_id=tokenizer.pad_token_id,
            eos_token_id=tokenizer.eos_token_id,  # None → 원래대로 복원
            use_cache=False,
        )

    new_tokens = outputs[0][prompt_len:]
    result = tokenizer.decode(new_tokens, skip_special_tokens=True).strip()
    # 반복 생성 방지 — 첫 번째 model 턴 응답만 추출
    if "\nmodel\n" in result:
        result = result.split("\nmodel\n")[0].strip()
    return result

def build_feedback(original: str, corrected: str):
    score = 100
    good: List[str]    = []
    improve: List[str] = []

    if len(original) >= 50:
        good.append("글의 분량이 충분해서 내용이 잘 전달돼요.")
    else:
        improve.append("글을 조금 더 길게 써보면 내용이 풍부해져요.")
        score -= 10

    sentences = [s.strip() for s in original.replace("!", ".").replace("?", ".").split(".") if s.strip()]
    if len(sentences) >= 3:
        good.append("여러 문장으로 생각을 잘 나눠서 표현했어요.")
    else:
        improve.append("문장을 더 나눠서 써보면 읽기 쉬워져요.")
        score -= 10

    if corrected and corrected != original:
        preview = corrected[:60] + "…" if len(corrected) > 60 else corrected
        improve.append(f"맞춤법과 표현을 다듬으면 더 좋아져요. 수정 예시: \"{preview}\"")
        score -= 5
    else:
        good.append("맞춤법과 표현이 자연스러워요.")

    score = max(0, min(100, score))
    return score, good, improve
# ======================================
# 엔드포인트
# ======================================
@app.get("/health")
def health():
    return {"status": "ok"}
@app.post("/api/feedback", response_model=FeedbackResponse)
def feedback(req: FeedbackRequest):
    try:
        text = (req.body or "").strip()

        if not text:
            raise HTTPException(status_code=400, detail="body is required")
        if len(text) > 1000:
            raise HTTPException(status_code=400, detail="body is too long (max 1000)")

        corrected            = run_model(text)
        score, good, improve = build_feedback(text, corrected)

        return FeedbackResponse(
            score=score,
            goodPoints=good,
            improvePoints=improve,
            meta={"engine": "gemma3-lora", "corrected": corrected},
        )

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"internal error: {type(e).__name__}: {e}")