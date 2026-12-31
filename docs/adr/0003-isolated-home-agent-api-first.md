# Isolated Home Agent With Cloud Flash Inference

We run a dedicated, tool-allowlisted **Home Agent** on the **Primary Host** backed by OpenCode Go (`DeepSeek V4.1 Flash`) using a `Models only` API key, completely separate from the user's **Personal Agent**, rather than sharing one agent instance with prompt guardrails or hosting a local ~1B LLM on the phone. Architectural separation guarantees that any dashboard request or prompt injection can only invoke explicit homelab REST/OpenAPI endpoints (alarms, status, Wi-Fi, camera info, synced backup schedules) with zero arbitrary shell, filesystem, or personal-account access, while cloud inference eliminates sustained CPU heat on the Exynos 9611.

## Considered Options

- **Single shared Personal Agent with IP/prompt guardrails**: Rejected—prompt rules are soft boundaries and an error or injection could reach personal tools and files.
- **Local ~1B quantized LLM on Galaxy A51**: Rejected—poor multi-step tool reliability and high sustained heat inside a hard case.

## Consequences

- Every local **Service** must expose a clean REST + OpenAPI schema so **Home Agent** tools map 1:1 to validated endpoints.
- **Personal Agent** and Paperclip appear strictly as read-only health cards on the **Dashboard** and are never controlled through the dashboard UI.
