"""Providers expose search/read/action/aclose using plain JSON dictionaries."""


def create_provider(settings):
    if settings.mode == 'fixture':
        from .fixtures import FixtureProvider
        return FixtureProvider()
    if settings.mode != 'live':
        raise ValueError('Unknown provider mode')
    missing = [name for name in ('llm_base_url', 'llm_model', 'llm_api_key')
               if not getattr(settings, name, '').strip()]
    if missing:
        raise ValueError('Missing live configuration: ' + ', '.join(name.upper() for name in missing))
    from .live import LiveProvider
    return LiveProvider(settings)
