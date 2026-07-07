#!/usr/bin/env python3
# /// script
# dependencies = ["openai", "httpx"]
# ///
"""Fusion Panel fan-out 腳本。

複刻 OpenRouter Fusion 概念：把同一個 prompt 平行發給多家
OpenAI 相容 LLM，收集回應供 Claude 綜合裁決。

用法：
    echo "決策問題" | uv run ~/.claude/skills/fusion-panel/fan_out.py
    echo "決策問題" | uv run ~/.claude/skills/fusion-panel/fan_out.py --json
    echo "機密問題" | uv run ~/.claude/skills/fusion-panel/fan_out.py --profile confidential
    echo "測試問題" | python3 ~/.claude/skills/fusion-panel/fan_out.py --dry-run

prompt 一律從 stdin 讀入，避免長 prompt 或含程式碼時的 shell escaping 問題。
openai／httpx 透過上方 uv inline script metadata 宣告，用 `uv run` 執行免預裝；
--dry-run 不會用到這兩個套件，任一台裝了 python3 的機器都能跑（離線自測用）。
"""

import argparse
import asyncio
import os
import sys


# ---------------------------------------------------------------------------
# Provider 設定
# ---------------------------------------------------------------------------

# panel profile：外部 LLM 的 OpenAI 相容端點（Gemini、Groq、Groq 上的 gpt-oss）；
# Claude 那席由 orchestrator 的 sub-agent 提供，不在本腳本內。
PANEL_PROVIDERS = [
    {
        "name": "Gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "default_model": "gemini-2.5-flash",  # 2025 年的免費 grounding 保底型號；新型號由 GEMINI_MODEL env 覆寫。
        "key_env": "GEMINI_API_KEY",
        "model_env": "GEMINI_MODEL",
        # 走 Google 原生 REST 端點以啟用免費的 Google Search grounding
        # （OpenAI 相容端點不支援 google_search）。
        "native_grounding": True,
    },
    {
        "name": "Groq",
        "base_url": "https://api.groq.com/openai/v1",
        "default_model": "llama-3.3-70b-versatile",
        "key_env": "GROQ_API_KEY",
        "model_env": "GROQ_MODEL",
        # 離線席：不自帶聯網，吃 orchestrator 前置的共用證據包。
        "inject_evidence": True,
    },
    # Groq 上的 OpenAI 開源權重模型，共用 GROQ_API_KEY
    {
        "name": "GPT-OSS",
        "base_url": "https://api.groq.com/openai/v1",
        "default_model": "openai/gpt-oss-120b",
        "key_env": "GROQ_API_KEY",
        "model_env": "GPTOSS_MODEL",
        # 離線席：同上，吃共用證據包。
        "inject_evidence": True,
    },
]

# confidential profile：對同一個自架（如 localhost vLLM）端點，
# 用不同 persona system prompt 發多次請求，模擬一個多角色審查小組。
CONFIDENTIAL_PERSONAS = [
    {"name": "資安審查者", "system": "你是嚴格的資安審查者，專注於找出安全風險、權限與資料外洩問題。"},
    {"name": "系統架構師", "system": "你是資深系統架構師，專注於可擴展性、可維護性與技術選型的長期影響。"},
    {"name": "魔鬼代言人", "system": "你是魔鬼代言人，刻意挑戰主流方案，找出被忽略的反例與失敗情境。"},
]


# 證據包注入模板：把共用證據包前置在原本的 user message 之前
# （只用於帶 inject_evidence 旗標的離線席，標頭中文需照規格原文）。
EVIDENCE_INJECTION_TEMPLATE = """\
[以下是供你參考的原始證據素材——含引言、來源連結與正反兩面觀點。這些是「事實素材」而非結論,請先自行整理出你認為關鍵的事實,再獨立推理作答,不要照單全收,也要留意素材可能遺漏的面向。]

{evidence}

=== 以下是你要回答的問題 ===
{prompt}"""


def _apply_evidence(provider, prompt, evidence):
    """若該 provider 帶 inject_evidence 旗標且證據包非空，前置證據包到 user 內容。

    否則回傳原 prompt（行為與未注入時完全一致）。
    """
    if provider.get("inject_evidence") and evidence:
        return EVIDENCE_INJECTION_TEMPLATE.format(evidence=evidence, prompt=prompt)
    return prompt


# 給 Claude 的五段綜合契約（預設文字模式結尾附上，用詞需與規格一致）。
SYNTHESIS_CONTRACT = """\
=== 給 Claude 的綜合指示 ===
請根據以上各家回應，產出下方「五段」綜合：
1. 共識 — 各家都同意的部分
2. 矛盾裁決 — 哪裡分歧，Claude 判斷誰對誰錯與理由
3. 獨特洞見 — 只有某一家提到、但有價值的點
4. 集體盲點 — 各家可能都漏掉的風險
5. 最終答案 — Claude 自己的裁決；各家都錯時敢直接推翻"""


# 全部 provider 都失敗／被略過時的指示（render_text 與 --json 的 meta 共用，避免兩處漂移）。
NO_RESULTS_INSTRUCTION = (
    "沒有任何 provider 成功回應。請 Claude 略過綜合步驟，"
    "改由 Claude 自行依專業知識直接回答使用者的問題。"
)


# ---------------------------------------------------------------------------
# 單一請求
# ---------------------------------------------------------------------------

def _effective_model(provider):
    """算出實際要用的 model：model_env 環境變數覆寫優先，否則用 default_model。"""
    return os.environ.get(provider.get("model_env", ""), "") or provider["default_model"]


def _dry_run_result(name, model):
    """--dry-run 用的固定 mock 結果：不發送任何請求，直接走完整組裝與輸出流程。"""
    return {
        "provider": name,
        "model": model,
        "status": "ok",
        "response": "[DRY-RUN] 這是離線自測用的固定回應，未發送任何網路請求。",
    }


async def _call_native_grounding(provider, prompt, timeout, system=None, evidence=None, dry_run=False):
    """走 Google 原生 REST 端點，啟用免費的 Google Search grounding。

    錯誤哲學與 call_provider 完全一致：缺 key → skipped；
    逾時與任何例外 → status="error"，沿用相同 dict 結構與訊息風格。
    grounding 成功時額外帶 grounded / sources 欄位。

    evidence 參數僅為簽名一致而存在；Gemini 走聯網 grounding、沒有
    inject_evidence 旗標，故 _apply_evidence 對它是 no-op，維持獨立搜尋。
    """
    name = provider["name"]
    model = _effective_model(provider)
    prompt = _apply_evidence(provider, prompt, evidence)

    if dry_run:
        return _dry_run_result(name, model)

    api_key = os.environ.get(provider["key_env"])
    if not api_key:
        return {
            "provider": name,
            "model": model,
            "status": "skipped",
            "reason": f"缺少環境變數 {provider['key_env']}，已略過此 provider。",
        }

    # 原生端點固定走 :generateContent，並開啟 google_search 工具。
    # 金鑰走 x-goog-api-key header，不進 URL query——httpx 的
    # HTTPStatusError 訊息含完整 URL，放 query 會讓金鑰在 4xx/5xx 時外洩。
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "tools": [{"google_search": {}}],
    }
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}

    async def _do_request():
        async with httpx.AsyncClient() as client:
            r = await client.post(
                url,
                json=body,
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": api_key,
                },
                timeout=timeout,
            )
            r.raise_for_status()
            return r.json()

    try:
        # 延遲載入：只有真的要發請求才需要 httpx，讓 --dry-run／未裝
        # httpx 的 python3 仍可執行（缺此套件會被下面 except 收斂成 error）。
        import httpx

        # 每家獨立 timeout，避免某家卡死拖垮其他。
        resp = await asyncio.wait_for(_do_request(), timeout=timeout)

        candidate = resp["candidates"][0]
        parts = candidate["content"]["parts"]
        content = "".join(part.get("text", "") for part in parts)

        # 有 groundingMetadata 代表這次有實際查網路。
        grounding = candidate.get("groundingMetadata")
        if grounding:
            sources = len(grounding.get("groundingChunks", []))
            grounded = True
        else:
            sources = 0
            grounded = False

        return {
            "provider": name,
            "model": model,
            "status": "ok",
            "response": content,
            "grounded": grounded,
            "sources": sources,
        }
    except asyncio.TimeoutError:
        return {
            "provider": name,
            "model": model,
            "status": "error",
            "error": f"逾時（超過 {timeout} 秒）。",
        }
    except Exception as exc:  # noqa: BLE001 - 任何 API/網路錯誤都收斂
        return {
            "provider": name,
            "model": model,
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
        }


async def call_provider(provider, prompt, timeout, system=None, evidence=None, dry_run=False):
    """呼叫單一 provider，回傳統一結構的結果 dict。

    任何例外都收斂成 status="error"，不讓整個程式崩潰。
    缺 key 則標記 status="skipped"，不發請求。

    evidence：orchestrator 前置的共用證據包。僅當該 provider 帶
    inject_evidence 旗標且 evidence 非空時才前置到 user 內容，其餘維持原樣。
    """
    # 帶 native_grounding 的 provider（Gemini）改走原生 grounding 路徑；
    # 其餘 provider 維持原本的 OpenAI SDK 路徑。
    if provider.get("native_grounding"):
        return await _call_native_grounding(
            provider, prompt, timeout, system=system, evidence=evidence, dry_run=dry_run
        )

    name = provider["name"]
    model = _effective_model(provider)

    if dry_run:
        return _dry_run_result(name, model)

    api_key = os.environ.get(provider["key_env"])
    if not api_key:
        return {
            "provider": name,
            "model": model,
            "status": "skipped",
            "reason": f"缺少環境變數 {provider['key_env']}，已略過此 provider。",
        }

    # 離線席（帶 inject_evidence 旗標）才前置共用證據包；其餘維持只有 prompt。
    prompt = _apply_evidence(provider, prompt, evidence)

    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    try:
        # 延遲載入：只有真的要發請求才需要 openai 套件，讓 --dry-run／未裝
        # openai 的 python3 仍可執行（缺此套件會被下面 except 收斂成 error）。
        from openai import AsyncOpenAI

        client = AsyncOpenAI(api_key=api_key, base_url=provider["base_url"])
        # 每家獨立 timeout，避免某家卡死拖垮其他。
        completion = await asyncio.wait_for(
            client.chat.completions.create(model=model, messages=messages),
            timeout=timeout,
        )
        content = completion.choices[0].message.content
        return {
            "provider": name,
            "model": model,
            "status": "ok",
            "response": content,
        }
    except asyncio.TimeoutError:
        return {
            "provider": name,
            "model": model,
            "status": "error",
            "error": f"逾時（超過 {timeout} 秒）。",
        }
    except Exception as exc:  # noqa: BLE001 - 任何 API/網路錯誤都收斂
        return {
            "provider": name,
            "model": model,
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
        }


# ---------------------------------------------------------------------------
# Profile 任務組裝
# ---------------------------------------------------------------------------

def build_tasks(profile, prompt, timeout, evidence=None, dry_run=False):
    """依 profile 組出要平行執行的 coroutine 清單。

    evidence：共用證據包，統一傳給各 call_provider；實際是否注入由各
    provider 的 inject_evidence 旗標決定（confidential 的 template 也帶旗標，會吃證據包）。
    dry_run：轉發給 call_provider，不影響這裡的 profile/env 檢查邏輯——
    confidential 缺環境變數時仍照舊印訊息並 exit(1)。
    """
    if profile == "panel":
        return [
            call_provider(p, prompt, timeout, evidence=evidence, dry_run=dry_run)
            for p in PANEL_PROVIDERS
        ]

    if profile == "confidential":
        base_url = os.environ.get("CONFIDENTIAL_BASE_URL")
        api_key = os.environ.get("CONFIDENTIAL_API_KEY")
        if not base_url or not api_key:
            print(
                "confidential profile 需要設定 CONFIDENTIAL_BASE_URL 與 "
                "CONFIDENTIAL_API_KEY 環境變數（指向你的自架 vLLM 等端點）。",
                file=sys.stderr,
            )
            sys.exit(1)

        model = os.environ.get("CONFIDENTIAL_MODEL", "") or "local-model"
        # 對同一端點用不同 persona 各發一次。
        provider_template = {
            "base_url": base_url,
            "default_model": model,
            "key_env": "CONFIDENTIAL_API_KEY",
            "model_env": "CONFIDENTIAL_MODEL",
            # 證據包是公開網路素材，注入本地端點無機密疑慮，故納入。
            "inject_evidence": True,
        }
        tasks = []
        for persona in CONFIDENTIAL_PERSONAS:
            provider = dict(provider_template, name=f"Confidential/{persona['name']}")
            tasks.append(
                call_provider(
                    provider, prompt, timeout, system=persona["system"],
                    evidence=evidence, dry_run=dry_run,
                )
            )
        return tasks

    print(f"未知的 profile：{profile}（支援 panel / confidential）。", file=sys.stderr)
    sys.exit(1)


# ---------------------------------------------------------------------------
# 輸出
# ---------------------------------------------------------------------------

def render_text(results):
    """人類可讀文字輸出，結尾附上五段綜合契約。"""
    lines = []
    for r in results:
        lines.append("=" * 60)
        lines.append(f"Provider: {r['provider']}  |  Model: {r['model']}  |  狀態: {r['status']}")
        lines.append("-" * 60)
        if r["status"] == "ok":
            # 若該家有實際聯網搜尋（grounding），先標一行；用 r.get 以免
            # 影響沒有這些欄位的其他 provider（Groq 不受影響）。
            if r.get("grounded"):
                lines.append(f"[已聯網搜尋，引用來源 {r.get('sources', 0)} 筆]")
            lines.append(r["response"])
        elif r["status"] == "skipped":
            lines.append(f"[略過] {r.get('reason', '未提供原因')}")
        else:
            lines.append(f"[錯誤] {r.get('error', '未知錯誤')}")
        lines.append("")

    ok_count = sum(1 for r in results if r["status"] == "ok")
    lines.append("=" * 60)
    if ok_count == 0:
        lines.append(NO_RESULTS_INSTRUCTION)
    else:
        lines.append(f"成功回應數：{ok_count} / {len(results)}")
        lines.append("")
        lines.append(SYNTHESIS_CONTRACT)

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def _read_evidence(evidence_file):
    """讀入證據包檔案；讀檔失敗只印警告到 stderr，當作沒有證據包繼續（degrade）。"""
    if not evidence_file:
        return None
    try:
        with open(evidence_file, "r", encoding="utf-8") as f:
            return f.read()
    except OSError as exc:
        print(
            f"警告：讀取證據包檔案 {evidence_file} 失敗（{type(exc).__name__}: {exc}），"
            "將當作沒有證據包繼續執行。",
            file=sys.stderr,
        )
        return None


async def run(profile, timeout, evidence_file=None, dry_run=False):
    prompt = sys.stdin.read().strip()
    if not prompt:
        print("錯誤：stdin 沒有讀到任何 prompt。", file=sys.stderr)
        sys.exit(1)

    evidence = _read_evidence(evidence_file)

    tasks = build_tasks(profile, prompt, timeout, evidence=evidence, dry_run=dry_run)
    # 每個 task 內部已 try/except；保險再加 return_exceptions。
    results = await asyncio.gather(*tasks, return_exceptions=True)

    # 將漏網的例外（理論上不該發生）也收斂成 error dict。
    normalized = []
    for r in results:
        if isinstance(r, dict):
            normalized.append(r)
        else:
            normalized.append({
                "provider": "unknown",
                "model": "unknown",
                "status": "error",
                "error": f"{type(r).__name__}: {r}",
            })
    return normalized


def main():
    parser = argparse.ArgumentParser(
        description="把同一個 prompt 平行發給多家 OpenAI 相容 LLM，收集回應供 Claude 綜合。",
    )
    parser.add_argument(
        "--profile",
        default="panel",
        help="provider 組合：panel（預設：Gemini、Groq 兩個外部 API）或 confidential（自架多 persona）。",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=60.0,
        help="每家 provider 的獨立 timeout 秒數（預設 60）。",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help=(
            "輸出結構化 JSON，而非人類可讀文字。輸出形狀為 "
            "{results: [...], meta: {ok_count, total, instruction}}"
            "（此為輸出格式變更，目前無已知程式化消費者）。"
        ),
    )
    parser.add_argument(
        "--evidence-file",
        default=None,
        help=(
            "證據包純文字檔（UTF-8）路徑。提供時，內容會前置給帶 inject_evidence "
            "旗標的離線席（Llama、gpt-oss）；聯網席（Gemini）不吃。讀檔失敗會印警告"
            "並當作沒有證據包繼續。"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="不發送任何網路請求，各 provider 回傳固定 mock 內容；用於離線自測（smoke test）。",
    )
    args = parser.parse_args()

    results = asyncio.run(
        run(args.profile, args.timeout, evidence_file=args.evidence_file, dry_run=args.dry_run)
    )

    if args.json:
        import json
        ok_count = sum(1 for r in results if r["status"] == "ok")
        instruction = SYNTHESIS_CONTRACT if ok_count > 0 else NO_RESULTS_INSTRUCTION
        output = {
            "results": results,
            "meta": {"ok_count": ok_count, "total": len(results), "instruction": instruction},
        }
        print(json.dumps(output, ensure_ascii=False, indent=2))
    else:
        print(render_text(results))


if __name__ == "__main__":
    main()
