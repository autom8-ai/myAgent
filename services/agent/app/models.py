"""Model construction. Any LiteLLM model id works; provider keys come from the environment."""

from google.adk.models.lite_llm import LiteLlm


def build_model(
    model_id: str, api_base: str | None = None, api_key: str | None = None, timeout: float | None = None
) -> LiteLlm:
    """LiteLlm for a model id such as openrouter/<provider>/<model>, anthropic/<model> or openai/<model>.

    LiteLLM reads the provider's own key (OPENROUTER_API_KEY, ANTHROPIC_API_KEY, GEMINI_API_KEY, ...) from the
    environment, so api_key is only needed for a custom endpoint. A custom api_base without a key gets a
    placeholder because local OpenAI-compatible servers ignore it but the client insists on one.
    """
    options: dict = {'num_retries': 0}
    if api_base:
        options['api_base'] = api_base
        options['api_key'] = api_key or 'local'
    elif api_key:
        options['api_key'] = api_key
    if timeout:
        options['timeout'] = timeout
    return LiteLlm(model=model_id, **options)
