# LiteLLM

OpenAI-compatible gateway in front of Ollama and hosted providers, with an
admin UI at https://ai.acbc.house/ui (the root page is only API docs).

- Models, keys and teams live in the shared Postgres (`litellm` database).
- Login is Keycloak through LiteLLM's generic SSO (client `litellm`, redirect
  `https://ai.acbc.house/sso/callback`). A new SSO user starts with a
  low role: promote them under Internal Users from an admin account.
  The env-var login (`UI_USERNAME`/`UI_PASSWORD`) is off
  (`config.yaml`); the master key is for API calls. SSO beyond 5 users may need LiteLLM's
  Enterprise licence; check their current terms.
- Ollama is at `http://ollama:11434` over the `ai` network: add it in the UI
  as an `ollama/<model>` model with that API base.
- Apps use LiteLLM virtual keys, not Keycloak.
