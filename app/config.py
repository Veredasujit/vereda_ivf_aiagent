"""
Environment-based configuration for Urvi AI Receptionist — Urvara Fertility Centre, Lucknow.
Copy .env.example → .env and fill in your keys before running.
"""
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8",extra="ignore",)

    # ── FreJun / Teler ──────────────────────────────────────────────
    TELER_API_KEY: str = ""
    TELER_FROM_NUMBER: str = "+918065179538"
    TELER_WEBHOOK_SECRET: str = ""   # optional — verifies X-Teler-Signature on /webhook

    # ── Deepgram (STT) ───────────────────────────────────────────────
    DEEPGRAM_API_KEY: str = ""
    DEEPGRAM_MODEL: str = "nova-3"
    DEEPGRAM_LANGUAGE: str = "hi"

    # ── OpenAI ──────────────────────────────────────────────────────
    OPENAI_API_KEY: str = ""
    OPENAI_MODEL: str = "gpt-4o-mini"

    # ── Sarvam AI (TTS) ─────────────────────────────────────────────
    SARVAM_API_KEY: str = ""
    SARVAM_TTS_MODEL: str = "bulbul:v3"
    SARVAM_SPEAKER: str = "simran"
    SARVAM_LANGUAGE: str = "hi-IN"
    SARVAM_SAMPLE_RATE: int = 8000

    ELEVENLABS_API_KEY: str = ""
    ELEVENLABS_VOICE_ID: str = ""
    ELEVEN_MODEL: str ="eleven_flash_v2_5"
    ELEVEN_LANGUAGE: str ="en"

    # ── Server ──────────────────────────────────────────────────────
    PUBLIC_HOST: str = "your-domain.com"
    PORT: int = 8005
    ENABLE_CONSOLE_LOGS: bool = True       # false = silence all console logging
    GREETING_DELAY_SECONDS: float = 1.0    # extra wait after audio path opens before greeting

    # ── CRM Sync (backend webhook) ──────────────────────────────────
    # All call lifecycle events, timing, transcript, leads and recording
    # URLs are POSTed here. See app/crm.py for the payload contract.
    CRM_WEBHOOK_URL: str = ""
    CRM_API_KEY: str = ""        # optional — sent as Authorization: Bearer <key>

    # ── WhatsApp: Call-End Notification (Interakt) ──────────────────
    IS_WHATSAPP_NOTIFICATION_ACTIVE: bool = False
    INTERAKT_API_KEY: str = ""                          # Interakt → Settings → Developer → API Key (Base64)
    WHATSAPP_ADMIN_NUMBER: str = "+919934601244"        # Clinic admin number to notify
    INTERAKT_TEMPLATE_NAME: str = "ai_agent_call_alert"

    # ── WhatsApp: Post-Call Thank-You to the CALLER (Interakt) ──────
    IS_CALLER_THANKYOU_ACTIVE: bool = False
    INTERAKT_THANKYOU_TEMPLATE_NAME: str = "vereda_call_thankyou"

    # ── WhatsApp: Callback Request Notification (Interakt) ──────────
    IS_CALLBACK_NOTIFICATION_ACTIVE: bool = False
    INTERAKT_CALLBACK_TEMPLATE_NAME: str = "ai_agent_callback_request"
    
    
    # ── WhatsApp: Post-Call Thank-You to the CALLER (Interakt) ──────
    IS_CALLER_THANKYOU_ACTIVE: bool = False
    INTERAKT_THANKYOU_TEMPLATE_NAME: str = "vereda_call_received"
    CLINIC_CONTACT_NUMBER: str = "9934601244"   # {{3}} in the template


settings = Settings()
