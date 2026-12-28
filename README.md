# fusion-panel-skill

Claude Code skill，複刻 [OpenRouter Fusion](https://openrouter.ai) 概念的多模型決策面板：把同一個重大決策問題平行發給多家 LLM（Gemini、Groq 上的 Llama 與 gpt-oss，外加一席 Claude sub-agent），再由 Claude 產出五段綜合（共識／矛盾裁決／獨特洞見／集體盲點／最終答案）。

專供值得花時間的重決策：架構設計、不可逆技術選型、best-practice 查證、預期有真實分歧的爭議題。例行 code 生成與有標準答案的查詢不適用。

## 安裝

```bash
git clone https://github.com/PttCodingMan/fusion-panel-skill.git
cd fusion-panel-skill
./install.sh
```

## 需求

- [uv](https://docs.astral.sh/uv/)（腳本以 inline metadata 宣告相依，`uv run` 自動處理）
- 環境變數：`GEMINI_API_KEY`、`GROQ_API_KEY`（缺哪家的 key 就自動略過該席，不會中斷）
- 可選：`GEMINI_MODEL`／`GROQ_MODEL`／`GPTOSS_MODEL` 覆寫預設型號

## 使用

在 Claude Code 對話中說「**幫我認真想一下** <你的決策問題>」即可觸發；其他觸發語：fusion、panel、多模型決策、盲點獵捕。

手動執行 fan-out：

```bash
echo "決策問題" | uv run ~/.claude/skills/fusion-panel/fan_out.py
```

- `--dry-run`：不出網的 mock 流程（smoke test 用）
- `--json`：結構化輸出 `{results, meta}`
- `--evidence-file <路徑>`：把研究步產出的證據包前置給離線席
- `--profile confidential`：改走自架 vLLM 端點（機密內容不外送），需 `CONFIDENTIAL_BASE_URL`／`CONFIDENTIAL_API_KEY`

## 授權

[MIT](LICENSE)
