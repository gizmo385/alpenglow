# LiteLLM

OpenAI-compatible gateway in front of Ollama and hosted providers, with an
admin UI at https://litellm.acbc.house/ui (the root page is only API docs).

- Models, keys and teams live in the shared Postgres (`litellm` database).
- Login is Keycloak through LiteLLM's generic SSO (client `litellm`, redirect
  `https://litellm.acbc.house/sso/callback`). A new SSO user starts with a
  low role: sign in once with the master key (or `/fallback/login`) and
  promote them under Internal Users. SSO beyond 5 users may need LiteLLM's
  Enterprise licence; check their current terms.
- Ollama is at `http://ollama:11434` over the `ai` network: add it in the UI
  as an `ollama/<model>` model with that API base.
- Apps use LiteLLM virtual keys, not Keycloak.
