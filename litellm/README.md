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
- Ollama (`http://ollama:11434`, over the `ai` network) is wired up in
  `config.yaml` for the models listed in `ollama/models.txt` (which `ollama-pull` downloads). Add a model there
  when you pull a new one, or add any other model in the UI.
- Apps use LiteLLM virtual keys, not Keycloak.
