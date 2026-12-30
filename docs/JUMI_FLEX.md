# Jumi Flex (bring-your-own-key) + chat composer model pill

Date: 30 Dec 2026. Product name stays **Jumi Harness** (no rename). The model
picker layout/interaction is pattern-only Jumi code - no third-party branding,
names, logos, assets or copy are used.

## Placement: pill + sheet in the chat composer

- The chat composer bottom row now reads, left to right:
  `+` | **model pill** | text input | mic | call | send. The pill sits right
  next to `+` (left of the input), exactly like a cloud chat composer; the
  existing mic / voice / call controls stay on the right unchanged.
- The pill label shows the active model: **`Jumi^2`** (default) or
  **`Jumi Flex`**. The choice persists in the `jumi_flex` prefs
  (`active_model`) and the pill refreshes in `onResume`.
- Tapping the pill opens the **"Choose a model"** sheet with EXACTLY two
  rows, in this order:
  1. **Jumi^2** - Default
  2. **Jumi Flex** - Bring your API to power Jumi Harness
  The selected row carries a checkmark. **Done** persists the selection and
  updates the pill. Provider presets are never rows of this picker - they
  live on the Jumi Flex setup screen. Picking Jumi Flex when no connection is
  verified opens the setup screen directly.

## Flex setup screen (`JumiFlexActivity`, internal / not exported)

- Provider presets (exactly six): **OpenAI**, **Anthropic**,
  **Google Gemini**, **DeepSeek**, **OpenRouter**, and
  **Generic OpenAI-compatible (custom base URL)**. Presets only fill the base
  URL + request format; the **model name is a free editable field** typed by
  the user - no model name is hard-coded or locked. Each preset has a small
  clearly named adapter on the Python side (`OpenAiAdapter`,
  `AnthropicAdapter`, `GeminiAdapter`, `DeepSeekAdapter`, `OpenRouterAdapter`,
  `GenericOpenAiCompatibleAdapter` in `jumi_runtime/flex_providers.py`);
  generic/custom talks the OpenAI-compatible shape. A format mismatch or
  unknown provider returns an honest `endpoint_invalid` / `model_not_found`
  (never a fake success).
- **API key custody**: masked password box
  (`TYPE_TEXT_VARIATION_PASSWORD`). Saving stores the key with
  `FlexTokenStore` - AES-256-GCM under an AndroidKeyStore key
  (`jumi_flex_api_key_v1`), the seated `RelayTokenStore` custody pattern. A
  blank field keeps the previously saved key; **Remove key** deletes it from
  custody. The key never reaches plaintext SharedPreferences/files/repo/log/
  chat/status, payload preview, error text or the egress ledger; it only
  rides the transient auth header of a confirmed request.
- **Endpoint rule** (Python `validate_provider_endpoint`): HTTPS only; no
  userinfo (`@` trick refused); port must be 443; loopback, private,
  link-local / cloud-metadata (`169.254.169.254`), reserved, multicast and
  unspecified literals refused; `.local`/`.internal`/`.localhost` names
  refused; redirects are re-validated on every hop (max 3) and a refused
  destination sends no request. The only localhost exception is the explicit
  CI/mock transport flag, never saved settings.
- **Test connection**: one light request (`max_tokens: 1`) only when the user
  taps the button. Honest statuses: `connected`, `auth_failed`,
  `network_failed`, `endpoint_invalid`, `model_not_found` (plus
  `api_key_missing` when no key). A failed test never shows connected;
  **Save & use** is enabled only after a connected test for the exact
  provider + model + base URL, and it activates Flex (`pill_label` =
  "Jumi Flex"). The setup screen shows the chosen provider + model.

## Routing + consent (`jumi_runtime/flex_providers.py`)

- The seated corrected routing (`pocket_runtime/capability_routing.py`) is
  reused unchanged: Jumi^2 is default, runs a bounded best effort, then
  self-checks (demand fit, schema valid, confidence, tests/postcondition).
  Only a verified pass goes through the existing gate; otherwise the bad
  patch is NOT applied and the user gets the reason code
  (`capability_limit` / `low_confidence` / `test_failed` /
  `budget_exceeded` / `scope_too_large`) with the honest message
  "amar limit e demand puron hocche na, API use korle better result somvab."
- **Flex mode** setting: **Off** / **Ask** (default) / **Auto**.
  - Off: the API is never called (local bounded flow only).
  - Ask: before any call the user sees the redacted payload preview (task +
    file list + blocked files list); the call happens only after explicit
    confirmation (`user_confirmed=True`). Pre-confirm: 0 calls.
  - Auto: calls only inside the user's token/time/cost caps; a cap hit stops
    with `budget_exceeded` and makes no call (no silent call).
- **Payload safety**: `secretfree.py` + `prepare_api_payload` reuse - `.env*`
  files, tokens, passwords, relay token and GitHub token are never sent; the
  preview lists the blocked files and the redacted task; the egress ledger
  records destination/bytes/purpose/model without the key.
- **No key / removed / invalid**: fails closed with `api_key_missing` /
  `auth_failed`; verified local work still runs; no fake API result.
- **API answer is only a proposal**: it still goes through the existing diff
  preview -> permission -> test -> postcondition verify gate;
  `apply_allowed` is never true without that gate, and a bad API patch stops
  with `test_failed`.

## Wiring

- Kotlin: `flex/FlexUiModel.kt` (pure-JVM 2-row picker model, pill label,
  Off/Ask/Auto, six presets), `FlexTokenStore.kt` (+ `FlexPrefs`,
  `AndroidFlexModelPrefs`), `JumiFlexActivity.kt`, composer pill + sheet in
  `MainActivity.kt`, Flex bridge methods in `ChaquopyVoiceTransport.kt`.
- Python: `jumi_runtime/flex_providers.py`, `android_bridge.flex_*`
  (`flex_status`, `flex_save`, `flex_test`, `flex_set_mode`,
  `flex_set_active_model`, `flex_save_and_use`). No new dependency: the
  transport is stdlib urllib with redirect re-validation.

## Proof and limits

- CI: Python tests (`test_flex_providers.py`) use mock provider transports
  only - no live API key, no network; the JVM seat (`FlexSeatTest`) and the
  Android APK jobs compile/run the UI seat and check source contracts.
- Not claimed: no live-API run, no phone/device test, no benchmark, no
  Cursor-parity claim. The Web Design Reviewer stays deferred.
