from __future__ import annotations

import json
import os
import re
from decimal import Decimal, InvalidOperation
import uuid
from typing import Any

import httpx

from .database import Database
from .models import OpenRouterModel, ProfileInput, ProviderModelScan, ProviderProfile, normalise_ollama_url, now_iso
from .security import SecretVault, mask_secret


class ProviderError(RuntimeError):
    def __init__(self, category: str, message: str):
        super().__init__(message)
        self.category = category
        self.safe_message = message


class ProfileNotFoundError(KeyError):
    """The requested profile does not exist. Any other KeyError is a bug, not a 404."""


MASKED_SECRET_MARKER = "••••"
# Ollama silently truncates prompts longer than num_ctx, so this must exceed the largest prompt.
OLLAMA_NUM_CTX = 16384
OPENROUTER_OFF_MESSAGE = "OpenRouter is turned off for this profile. Turn it on in Settings."
OLLAMA_OFF_MESSAGE = "Ollama is turned off for this profile. Turn it on in Settings."
OLLAMA_UNREACHABLE = "Could not reach Ollama at this address. From Docker use http://host.docker.internal:11434. On Linux, start Ollama with OLLAMA_HOST=0.0.0.0."
LEGACY_SECRET_KEY = "elevenlabsKey"

FALLBACKS = {
    "planning": "Deterministic sentence and phrase planner",
    "captions": "Canonical timed transcript",
    "media": "Personal Library, licensed/no-key source, then relevant text card",
}

_TEST_FAILURE_MESSAGES = {
    "timeout": ("timeout_offline", "OpenRouter could not be reached"),
    "offline": ("timeout_offline", "OpenRouter could not be reached"),
    "401": ("invalid_credentials", "OpenRouter rejected the saved credentials"),
    "403": ("invalid_credentials", "OpenRouter rejected the saved credentials"),
    "408": ("timeout_offline", "OpenRouter could not be reached"),
    "429": ("rate_limited", "OpenRouter rate limit reached. Wait and retry."),
    "404": ("unavailable_model", "The selected OpenRouter model is unavailable. Choose another model in Settings."),
    "422": ("unavailable_model", "The selected OpenRouter model is unavailable. Choose another model in Settings."),
    "500": ("timeout_offline", "OpenRouter is temporarily unavailable"),
    "502": ("timeout_offline", "OpenRouter is temporarily unavailable"),
    "503": ("timeout_offline", "OpenRouter is temporarily unavailable"),
    "504": ("timeout_offline", "OpenRouter is temporarily unavailable"),
    "malformed": ("malformed_response", "OpenRouter returned a plan that could not be validated."),
}


def test_openrouter_failure() -> tuple[str, str] | None:
    """Return the explicit isolated-E2E provider failure, never in production."""
    if os.getenv("S6_TEST_MODE", "").strip() != "1":
        return None
    failure = os.getenv("S6_TEST_OPENROUTER_FAILURE", "").strip().casefold()
    return _TEST_FAILURE_MESSAGES.get(failure)


def openrouter_base_url() -> str:
    """OpenRouter API root. Isolated E2E stacks (S6_TEST_MODE=1 only) may point
    it at a local mock provider; production always uses openrouter.ai."""
    override = os.getenv("S6_TEST_OPENROUTER_BASE_URL", "").strip().rstrip("/")
    if os.getenv("S6_TEST_MODE", "").strip() == "1" and override.startswith("http://"):
        return override
    return "https://openrouter.ai/api/v1"


def ollama_model_missing(model: str) -> str:
    return f'Model "{model}" is not on this Ollama server. Run: ollama pull {model}'


def provider_runtime_message(error: Exception, service: str) -> str:
    if isinstance(error, ProviderError):
        return error.safe_message
    if isinstance(error, httpx.HTTPStatusError):
        status_code = error.response.status_code
        if status_code in {401, 403}:
            return f"{service} credentials were rejected"
        if status_code == 429:
            return f"{service} is rate limited"
        if status_code in {404, 422}:
            return f"The configured {service} model or voice is unavailable"
        return f"{service} is temporarily unavailable"
    if isinstance(error, (httpx.TimeoutException, httpx.RequestError)):
        return f"{service} is offline or timed out"
    return f"{service} returned an unreadable response"


class ProfileService:
    def __init__(self, db: Database, vault: SecretVault):
        self.db = db
        self.vault = vault
        self._migrate_legacy_secrets()

    @staticmethod
    def _decode(raw: bytes | None) -> dict[str, str]:
        if not raw:
            return {}
        try:
            value = json.loads(raw)
            return {str(key): str(item) for key, item in value.items() if item}
        except (json.JSONDecodeError, UnicodeDecodeError, TypeError, AttributeError):
            return {}

    @staticmethod
    def _credential(value: str | None, previous: str = "") -> str:
        """Normalize a newly entered secret without accepting a masked value."""
        if not ProfileService._has_new_credential(value):
            return previous.strip()
        return value.strip()

    @staticmethod
    def _has_new_credential(value: str | None) -> bool:
        return bool(value and value.strip() and MASKED_SECRET_MARKER not in value.strip())

    def _read_secret(self, profile_id: str, profile_persistence: str, encrypted: bytes | None) -> dict[str, str]:
        raw = self.vault.get_session(profile_id) if profile_persistence == "session" else self.vault.decrypt(encrypted)
        secrets = self._decode(raw)
        if LEGACY_SECRET_KEY in secrets:
            # An old installation may still contain the retired provider key. Drop
            # it on first read and re-encrypt only the supported OpenRouter secret.
            secrets.pop(LEGACY_SECRET_KEY, None)
            cleaned = json.dumps(secrets, separators=(",", ":")).encode()
            if profile_persistence == "session":
                self.vault.set_session(profile_id, cleaned)
            else:
                self.db.replace_profile_secret(profile_id, self.vault.encrypt(cleaned))
        return secrets

    def _migrate_legacy_secrets(self) -> None:
        for profile in self.db.list_profiles():
            record = self.db.get_profile(profile.id)
            if record:
                self._read_secret(profile.id, profile.persistence, record[1])

    def secrets(self, profile_id: str) -> dict[str, str]:
        record = self.db.get_profile(profile_id)
        if not record:
            return {}
        profile, encrypted = record
        return self._read_secret(profile_id, profile.persistence, encrypted)

    def selected_secrets(self, *, include_environment: bool = True) -> tuple[ProviderProfile | None, dict[str, str]]:
        profile = next((item for item in self.db.list_profiles() if item.selected), None)
        secrets = self.secrets(profile.id) if profile else {}
        if include_environment:
            secrets.setdefault("openrouterKey", os.getenv("OPENROUTER_API_KEY", ""))
        return profile, {key: value for key, value in secrets.items() if value}

    def smart_available(self) -> bool:
        """True only when the selected OpenRouter profile is configured and connected."""
        for profile in self.db.list_profiles():
            if not profile.selected or not profile.openrouter_enabled or not profile.openrouter_configured or profile.text_status != "connected":
                continue
            if self.secrets(profile.id).get("openrouterKey"):
                return True
        return False

    def save(self, value: ProfileInput, profile_id: str | None = None) -> ProviderProfile:
        profile_id = profile_id or str(uuid.uuid4())
        existing = self.db.get_profile(profile_id)
        previous = self.secrets(profile_id) if existing else {}
        key = self._credential(value.openrouter_key, previous.get("openrouterKey", ""))
        previous_profile = existing[0] if existing else None
        text_unchanged = bool(previous_profile and not self._has_new_credential(value.openrouter_key) and value.text_model_id == previous_profile.text_model_id)
        metadata_model_id = value.youtube_metadata_model_id or (previous_profile.youtube_metadata_model_id if previous_profile else "google/gemini-2.5-flash-lite")
        auto_seo_titles = value.auto_seo_titles if value.auto_seo_titles is not None else (previous_profile.auto_seo_titles if previous_profile else True)
        previous_ollama_url = previous_profile.ollama_url if previous_profile else None
        previous_ollama_model = previous_profile.ollama_model if previous_profile else None
        # None keeps the saved endpoint (other Settings actions do not send it); "" clears it.
        ollama_url = previous_ollama_url if value.ollama_url is None else (value.ollama_url or None)
        if ollama_url:
            requested_model = value.ollama_model if value.ollama_model is not None else (previous_ollama_model or "")
            ollama_model = requested_model.strip().removesuffix(":latest") or None
        else:
            ollama_model = None
        ollama_unchanged = bool(previous_profile and ollama_url and ollama_url == previous_ollama_url and ollama_model == previous_ollama_model)
        openrouter_enabled = value.openrouter_enabled if value.openrouter_enabled is not None else (previous_profile.openrouter_enabled if previous_profile else True)
        ollama_enabled = value.ollama_enabled if value.ollama_enabled is not None else (previous_profile.ollama_enabled if previous_profile else True)
        profile = ProviderProfile(
            id=profile_id, name=value.name, text_model_id=value.text_model_id, youtube_metadata_model_id=metadata_model_id, auto_seo_titles=auto_seo_titles, selected=value.selected, persistence=value.persistence,
            openrouter_configured=bool(key), openrouter_masked=mask_secret(key),
            text_status=previous_profile.text_status if text_unchanged else ("configured" if key else "not_configured"),
            text_message=previous_profile.text_message if text_unchanged else ("Ready to test" if key else "Optional; deterministic local planning remains available"),
            text_last_checked_at=previous_profile.text_last_checked_at if text_unchanged else None,
            ollama_url=ollama_url, ollama_model=ollama_model,
            openrouter_enabled=openrouter_enabled, ollama_enabled=ollama_enabled,
            ollama_status=previous_profile.ollama_status if ollama_unchanged else ("configured" if ollama_url else "not_configured"),
            ollama_message=previous_profile.ollama_message if ollama_unchanged else ("Ready to test" if ollama_url else None),
            ollama_last_checked_at=previous_profile.ollama_last_checked_at if ollama_unchanged else None,
            status="configured" if key or ollama_url else "local only",
            capabilities=["OpenRouter text generation"] if key else [],
            fallbacks=FALLBACKS,
        )
        raw = json.dumps({"openrouterKey": key}, separators=(",", ":")).encode()
        if value.persistence == "session":
            self.vault.set_session(profile_id, raw)
            self.db.save_profile(profile, b"")
        else:
            self.vault.delete_session(profile_id)
            self.db.save_profile(profile, self.vault.encrypt(raw))
        return profile

    def duplicate(self, profile_id: str) -> ProviderProfile:
        record = self.db.get_profile(profile_id)
        if not record:
            raise ProfileNotFoundError(profile_id)
        profile, _ = record
        secrets = self.secrets(profile_id)
        return self.save(ProfileInput(
            name=f"{profile.name} copy", text_model_id=profile.text_model_id, youtube_metadata_model_id=profile.youtube_metadata_model_id, auto_seo_titles=profile.auto_seo_titles, openrouter_key=secrets.get("openrouterKey"),
            ollama_url=profile.ollama_url, ollama_model=profile.ollama_model,
            openrouter_enabled=profile.openrouter_enabled, ollama_enabled=profile.ollama_enabled,
            persistence=profile.persistence, selected=False,
        ))

    @staticmethod
    def _http_failure(status_code: int, service: str) -> tuple[str, str]:
        if status_code in {401, 403}:
            return "invalid_credentials", f"{service} rejected the saved credentials"
        if status_code == 402:
            return "insufficient_balance", f"{service} requires available balance for this request"
        if status_code == 429:
            return "rate_limited", f"{service} is rate limited; try again later"
        if status_code in {404, 422}:
            return "unavailable", f"The configured {service} model is unavailable"
        if status_code in {408, 500, 502, 503, 504}:
            return "provider_service_failure", f"{service} is temporarily unavailable"
        return "provider_service_failure", f"{service} returned an unexpected response"

    @staticmethod
    def _model_from_entry(entry: object) -> OpenRouterModel | None:
        if not isinstance(entry, dict):
            return None
        model_id = entry.get("id")
        if not isinstance(model_id, str) or not model_id.strip():
            return None
        name = entry.get("name")
        context = entry.get("context_length")
        architecture = entry.get("architecture") if isinstance(entry.get("architecture"), dict) else {}
        raw_modalities = architecture.get("output_modalities", entry.get("output_modalities", []))
        modalities = [item.strip() for item in raw_modalities if isinstance(item, str) and item.strip()] if isinstance(raw_modalities, list) else []
        raw_parameters = entry.get("supported_parameters", [])
        supported_parameters = [item.strip() for item in raw_parameters if isinstance(item, str) and item.strip()] if isinstance(raw_parameters, list) else []
        pricing = entry.get("pricing") if isinstance(entry.get("pricing"), dict) else {}
        prices = [pricing.get(name) for name in ("prompt", "completion", "input", "output") if pricing.get(name) is not None]
        normalized_prices: dict[str, str] = {}
        for price_name in ("prompt", "completion"):
            raw_price = pricing.get(price_name)
            try:
                parsed_price = Decimal(str(raw_price))
                if parsed_price.is_finite() and parsed_price >= 0:
                    normalized_prices[price_name] = str(parsed_price)
            except (InvalidOperation, ValueError):
                continue
        free = model_id.endswith(":free") or bool(prices) and all(str(price) in {"0", "0.0", "0.00"} for price in prices)
        return OpenRouterModel(
            id=model_id, name=name.strip() if isinstance(name, str) and name.strip() else model_id,
            context_length=context if isinstance(context, int) and not isinstance(context, bool) and context > 0 else None,
            output_modalities=modalities, supported_parameters=supported_parameters, free=free, pricing=normalized_prices or None,
        )

    def ollama_available(self) -> bool:
        """True when the selected profile has an Ollama endpoint saved (no test required)."""
        profile = next((item for item in self.db.list_profiles() if item.selected), None)
        return bool(profile and profile.ollama_url and profile.ollama_enabled)

    def _selected_ollama_profile(self) -> ProviderProfile:
        profile = next((item for item in self.db.list_profiles() if item.selected), None)
        if not profile or not profile.ollama_url:
            raise ProviderError("not_configured", "Ollama is not configured. Add an endpoint in Settings.")
        if not profile.ollama_enabled:
            raise ProviderError("not_configured", OLLAMA_OFF_MESSAGE)
        return profile

    async def ollama_models(self, base_url: str | None = None) -> list[OpenRouterModel]:
        """List models from an Ollama server's /api/tags, in the shape the metadata gates expect.

        Local models are free, so pricing is zero. The context length is the engine's num_ctx,
        which is the real limit the engine sends.
        """
        if base_url is None:
            base_url = self._selected_ollama_profile().ollama_url or ""
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(10, connect=5), follow_redirects=False) as client:
                response = await client.get(f"{base_url}/api/tags")
        except (httpx.TimeoutException, httpx.RequestError, httpx.InvalidURL) as exc:
            raise ProviderError("timeout_offline", OLLAMA_UNREACHABLE) from exc
        if response.status_code >= 400:
            category, message = self._http_failure(response.status_code, "Ollama")
            raise ProviderError(category, message)
        try:
            payload = response.json()
            entries = payload.get("models") if isinstance(payload, dict) else None
        except ValueError as exc:
            raise ProviderError("malformed_response", "Ollama returned an unreadable model list.") from exc
        if not isinstance(entries, list):
            raise ProviderError("malformed_response", "Ollama returned an unreadable model list.")
        models: dict[str, tuple[float, OpenRouterModel]] = {}
        for entry in entries:
            name = entry.get("name") if isinstance(entry, dict) else None
            if not isinstance(name, str) or not name.strip():
                continue
            capabilities = entry.get("capabilities")
            if isinstance(capabilities, list) and capabilities and "completion" not in capabilities:
                continue
            model_id = name.strip().removesuffix(":latest")
            details = entry.get("details") if isinstance(entry.get("details"), dict) else {}
            size = re.fullmatch(r"\s*(\d+\.?\d*|\.\d+)\s*([KMGTPE]?B?)\s*", str(details.get("parameter_size") or ""), re.I)
            scale = {"": 1e12, "K": 1e3, "KB": 1e3, "M": 1e6, "MB": 1e6, "B": 1e9, "G": 1e9, "GB": 1e9, "T": 1e12, "TB": 1e12, "P": 1e15, "PB": 1e15, "E": 1e18, "EB": 1e18}
            order = float(size.group(1)) * scale[size.group(2).upper()] if size else 1e12
            models[model_id] = (order, OpenRouterModel(
                id=model_id, name=model_id, context_length=OLLAMA_NUM_CTX, output_modalities=["text"],
                supported_parameters=["response_format"], free=True, pricing={"prompt": "0", "completion": "0"},
            ))
        return [item for _, item in sorted(models.values(), key=lambda pair: (pair[0], pair[1].id))]

    async def _ollama_chat(self, base_url: str, model: str, messages: list[dict[str, str]], schema: dict[str, Any], *, temperature: float, max_tokens: int) -> tuple[dict[str, Any], dict[str, Any]]:
        """One native /api/chat call with a JSON schema. The response body is never echoed into errors."""
        num_predict = max(1, min(max_tokens, 2000))
        # Ollama silently drops the oldest tokens past num_ctx, so refuse oversized prompts with a clear error.
        approx_prompt_tokens = sum(len(str(message.get("content", ""))) for message in messages) // 3 + 1
        if approx_prompt_tokens + num_predict > OLLAMA_NUM_CTX:
            raise ProviderError("unavailable", "This project has too many clips for the Ollama context window. Choose fewer clips or another provider.")
        payload = {
            "model": model, "messages": messages, "stream": False, "think": False, "format": schema,
            "options": {"temperature": temperature, "num_ctx": OLLAMA_NUM_CTX, "num_predict": num_predict},
        }
        try:
            # Local models can take minutes to load, so the read timeout is long. One attempt only.
            async with httpx.AsyncClient(timeout=httpx.Timeout(300, connect=10), follow_redirects=False) as client:
                response = await client.post(f"{base_url}/api/chat", json=payload)
        except (httpx.TimeoutException, httpx.RequestError, httpx.InvalidURL) as exc:
            raise ProviderError("timeout_offline", OLLAMA_UNREACHABLE) from exc
        if response.status_code >= 400:
            category, message = self._http_failure(response.status_code, "Ollama")
            raise ProviderError(category, message)
        try:
            body = response.json()
            result = json.loads(body["message"]["content"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ProviderError("malformed_response", "Ollama returned a response that could not be validated.") from exc
        if not isinstance(result, dict):
            raise ProviderError("malformed_response", "Ollama returned a response that could not be validated.")
        usage = {
            "prompt_tokens": body.get("prompt_eval_count") if isinstance(body.get("prompt_eval_count"), int) else None,
            "completion_tokens": body.get("eval_count") if isinstance(body.get("eval_count"), int) else None,
            "cost": 0,
        }
        return result, usage

    async def _ollama_json(self, messages: list[dict[str, str]], schema: dict[str, Any], *, model_id: str | None, temperature: float, max_tokens: int | None, include_usage: bool) -> dict[str, Any] | tuple[dict[str, Any], dict[str, Any]]:
        profile = self._selected_ollama_profile()
        model = model_id or profile.ollama_model
        if not model:
            models = await self.ollama_models(profile.ollama_url)
            if not models:
                raise ProviderError("unavailable", "No text-generation models are available on this Ollama server.")
            model = models[0].id
        if model_id:
            models = await self.ollama_models(profile.ollama_url)
            if not any(item.id == model_id for item in models):
                raise ProviderError("unavailable", ollama_model_missing(model_id))
        result, usage = await self._ollama_chat(profile.ollama_url or "", model, messages, schema, temperature=temperature, max_tokens=max_tokens or 2000)
        return (result, usage) if include_usage else result

    async def openrouter_models(self, output_modalities: str | None = None, *, ollama: bool = False) -> list[OpenRouterModel]:
        if ollama:
            return await self.ollama_models()
        profile, secrets = self.selected_secrets(include_environment=False)
        if profile and not profile.openrouter_enabled:
            raise ProviderError("not_configured", OPENROUTER_OFF_MESSAGE)
        if not profile or not profile.openrouter_configured or profile.text_status != "connected":
            raise ProviderError("not_configured", "OpenRouter is not configured. Test the selected profile in Settings.")
        key = secrets.get("openrouterKey")
        if not key:
            raise ProviderError("not_configured", "OpenRouter is not configured. Test the selected profile in Settings.")
        return await self._fetch_openrouter_models(key, output_modalities)

    async def _fetch_openrouter_models(self, key: str, output_modalities: str | None) -> list[OpenRouterModel]:
        """One provider call for the model list. Callers choose the key; nothing is cached."""
        params = {"output_modalities": output_modalities} if output_modalities else None
        try:
            async with httpx.AsyncClient(timeout=12, follow_redirects=False) as client:
                response = await client.get(f"{openrouter_base_url()}/models", params=params, headers={"Authorization": f"Bearer {key}"})
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            raise ProviderError("timeout_offline", "OpenRouter is offline or timed out. Try again later.") from exc
        if response.status_code >= 400:
            category, message = self._http_failure(response.status_code, "OpenRouter")
            raise ProviderError(category, message)
        try:
            payload = response.json()
            entries = payload.get("data") if isinstance(payload, dict) else None
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ProviderError("malformed_response", "OpenRouter returned an unreadable model list.") from exc
        if not isinstance(entries, list):
            raise ProviderError("malformed_response", "OpenRouter returned an unreadable model list.")
        models = {model.id: model for entry in entries if (model := self._model_from_entry(entry)) is not None}
        if output_modalities and any(model.output_modalities for model in models.values()):
            models = {key: model for key, model in models.items() if output_modalities in model.output_modalities}
        return [models[model_id] for model_id in sorted(models)]

    async def test(self, profile_id: str) -> ProviderProfile:
        record = self.db.get_profile(profile_id)
        if not record:
            raise ProfileNotFoundError(profile_id)
        profile, _ = record
        secrets = self.secrets(profile_id)
        key = secrets.get("openrouterKey")
        openrouter_on, ollama_on = profile.openrouter_enabled, profile.ollama_enabled
        # A switched-off provider keeps its status, message and timestamp untouched.
        if openrouter_on:
            profile.text_status = "not_configured" if not key else "configured"
            profile.text_message = "Optional; deterministic local planning remains available" if not key else "Ready to test"
            profile.text_last_checked_at = None
        if openrouter_on and key:
            async with httpx.AsyncClient(timeout=12, follow_redirects=False) as client:
                try:
                    models = await self._fetch_openrouter_models(key, None)
                    profile.text_last_checked_at = now_iso()
                    if not any(item.id == profile.text_model_id for item in models):
                        profile.text_status, profile.text_message = "unavailable", "The configured OpenRouter text model is unavailable"
                    else:
                        response = await client.post(
                            f"{openrouter_base_url()}/chat/completions",
                            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                            json={"model": profile.text_model_id, "messages": [{"role": "user", "content": "Return exactly the JSON object {\"ok\":true}."}], "temperature": 0, "response_format": {"type": "json_object"}},
                        )
                        if response.status_code >= 400:
                            profile.text_status, profile.text_message = self._http_failure(response.status_code, "OpenRouter")
                        else:
                            try:
                                valid = json.loads(response.json()["choices"][0]["message"]["content"]).get("ok") is True
                            except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError):
                                valid = False
                            profile.text_status, profile.text_message = ("connected", "Connected; text generation succeeded") if valid else ("malformed_response", "OpenRouter returned an unreadable text-generation response")
                except ProviderError as exc:
                    profile.text_status, profile.text_message = exc.category, exc.safe_message
                except (httpx.TimeoutException, httpx.RequestError):
                    profile.text_status, profile.text_message = "timeout_offline", "OpenRouter is offline or timed out; local planning remains available"
        if profile.ollama_url and ollama_on:
            profile.ollama_status, profile.ollama_message = "configured", "Ready to test"
            try:
                models = await self.ollama_models(profile.ollama_url)
                model_id = profile.ollama_model
                if model_id and not any(item.id == model_id for item in models):
                    profile.ollama_status, profile.ollama_message = "unavailable", ollama_model_missing(model_id)
                elif not models:
                    profile.ollama_status, profile.ollama_message = "unavailable", "No text-generation models are available on this Ollama server."
                else:
                    model_id = model_id or models[0].id
                    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"], "additionalProperties": False}
                    result, _ = await self._ollama_chat(profile.ollama_url, model_id, [{"role": "user", "content": 'Return exactly the JSON object {"ok":true}.'}], schema, temperature=0, max_tokens=20)
                    if result.get("ok") is True:
                        profile.ollama_model = model_id
                        profile.ollama_status, profile.ollama_message = "connected", "Connected; Ollama text generation succeeded"
                    else:
                        profile.ollama_status, profile.ollama_message = "malformed_response", "Ollama returned an unreadable text-generation response"
            except ProviderError as exc:
                profile.ollama_status, profile.ollama_message = exc.category, exc.safe_message
            profile.ollama_last_checked_at = now_iso()
        text_connected = openrouter_on and profile.text_status == "connected"
        ollama_connected = ollama_on and profile.ollama_status == "connected"
        any_connected = text_connected or ollama_connected
        profile.status = "connected" if any_connected else ("configured" if (openrouter_on and key) or (ollama_on and profile.ollama_url) else "local only")
        profile.capabilities = (["OpenRouter text generation"] if text_connected else []) + (["Ollama text generation"] if ollama_connected else [])
        self.db.save_profile(profile)
        return profile

    async def scan_models(self, value: ProviderModelScan) -> list[OpenRouterModel]:
        """Fresh model list for one provider, from the typed credential or the saved profile.

        Nothing is stored or cached. A typed key or endpoint is used for this call only, and the
        environment key is never used, so the list matches the profile being edited.
        """
        profile: ProviderProfile | None = None
        saved: dict[str, str] = {}
        if value.profile_id is not None:
            record = self.db.get_profile(value.profile_id)
            if not record:
                raise ProfileNotFoundError(value.profile_id)
            profile = record[0]
            saved = self.secrets(value.profile_id)
        if value.provider == "ollama":
            if profile is not None and not profile.ollama_enabled:
                raise ProviderError("not_configured", OLLAMA_OFF_MESSAGE)
            typed_url = (value.ollama_url or "").strip()
            base_url = normalise_ollama_url(typed_url) if typed_url else (profile.ollama_url if profile else None)
            if not base_url:
                raise ProviderError("not_configured", "Add your Ollama endpoint to scan its models.")
            return await self.ollama_models(base_url)
        if profile is not None and not profile.openrouter_enabled:
            raise ProviderError("not_configured", OPENROUTER_OFF_MESSAGE)
        typed_key = (value.openrouter_key or "").strip()
        key = typed_key if self._has_new_credential(typed_key) else saved.get("openrouterKey", "")
        if not key:
            raise ProviderError("not_configured", "Add your OpenRouter API key to scan its models.")
        return await self._fetch_openrouter_models(key, "text")

    async def openrouter_json(self, messages: list[dict[str, str]], schema: dict[str, Any], *, require_saved_profile: bool = False, model_id: str | None = None, temperature: float = 0, max_tokens: int | None = None, provider: dict[str, Any] | None = None, reasoning: dict[str, Any] | None = None, include_usage: bool = False, ollama: bool = False) -> dict[str, Any] | tuple[dict[str, Any], dict[str, Any]] | None:
        if ollama:
            # Checked first so an Ollama job can never reach OpenRouter, even with a saved key.
            return await self._ollama_json(messages, schema, model_id=model_id, temperature=temperature, max_tokens=max_tokens, include_usage=include_usage)
        profile, secrets = self.selected_secrets(include_environment=not require_saved_profile)
        # Checked before any key is used, so the OPENROUTER_API_KEY fallback is blocked too.
        if profile and not profile.openrouter_enabled:
            raise ProviderError("not_configured", OPENROUTER_OFF_MESSAGE)
        if require_saved_profile and (not profile or profile.text_status != "connected"):
            return None
        key = secrets.get("openrouterKey")
        if not key or not profile:
            return None
        if failure := test_openrouter_failure():
            category, message = failure
            raise ProviderError(category, message)
        if model_id:
            models = await self.openrouter_models()
            if not any(model.id == model_id for model in models):
                raise ProviderError("unavailable", "The selected OpenRouter text model is no longer available. Choose another model in Settings.")
        payload = {"model": model_id or profile.text_model_id, "messages": messages, "temperature": temperature, "response_format": {"type": "json_schema", "json_schema": {"name": "s6_result", "strict": True, "schema": schema}}}
        if max_tokens is not None:
            # Callers bound their own budgets; this ceiling only stops runaway
            # requests. Batched SEO metadata needs ~180 tokens per clip.
            payload["max_tokens"] = max(1, min(max_tokens, 2000))
        if provider is not None:
            payload["provider"] = provider
        if reasoning is not None:
            payload["reasoning"] = reasoning
        async with httpx.AsyncClient(timeout=45, follow_redirects=False) as client:
            for attempt in range(2):
                try:
                    response = await client.post(f"{openrouter_base_url()}/chat/completions", headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"}, json=payload)
                except (httpx.TimeoutException, httpx.RequestError) as exc:
                    if attempt == 0:
                        continue
                    raise ProviderError("timeout_offline", "OpenRouter could not be reached") from exc
                if response.status_code in {401, 403}:
                    raise ProviderError("invalid_credentials", "OpenRouter rejected the saved credentials. Test the profile in Settings.")
                if response.status_code == 429:
                    raise ProviderError("rate_limited", "OpenRouter rate limit reached. Wait and retry.")
                if response.status_code in {404, 422}:
                    raise ProviderError("unavailable", "The selected OpenRouter text model is unavailable. Choose another model in Settings.")
                if response.status_code in {408, 500, 502, 503, 504}:
                    if attempt == 0:
                        continue
                    raise ProviderError("timeout_offline", "OpenRouter is temporarily unavailable. Try again later.")
                if response.status_code >= 400:
                    raise ProviderError("provider_service_failure", "OpenRouter request was rejected")
                try:
                    content = response.json()["choices"][0]["message"]["content"]
                    result = json.loads(content)
                except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
                    raise ProviderError("malformed_response", "OpenRouter returned a plan that could not be validated.") from exc
                if not isinstance(result, dict):
                    raise ProviderError("malformed_response", "OpenRouter returned a plan that could not be validated.")
                if include_usage:
                    usage = response.json().get("usage")
                    return result, usage if isinstance(usage, dict) else {}
                return result
        raise ProviderError("timeout_offline", "OpenRouter could not be reached")

    def delete(self, profile_id: str) -> None:
        self.vault.delete_session(profile_id)
        self.db.delete_profile(profile_id)
