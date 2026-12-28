from flask import current_app
from supabase import create_client
from supabase.lib.client_options import SyncClientOptions
from supabase_auth import SyncMemoryStorage


class SupabaseConfigurationError(ValueError):
    pass


def get_supabase_client(storage=None):
    url = current_app.config["SUPABASE_URL"]
    key = current_app.config["SUPABASE_PUBLISHABLE_KEY"]
    if not url or not key or not key.startswith("sb_publishable_"):
        raise SupabaseConfigurationError("Supabase URL 또는 공개 키가 올바르지 않습니다.")

    # 요청마다 별도 클라이언트를 사용해 사용자 인증 상태가 섞이지 않게 합니다.
    return create_client(
        url,
        key,
        options=SyncClientOptions(
            auto_refresh_token=False,
            persist_session=False,
            flow_type="pkce",
            storage=storage if storage is not None else SyncMemoryStorage(),
            postgrest_client_timeout=10,
        ),
    )
