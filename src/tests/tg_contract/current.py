"""Load reviewed current overlays without changing archived traces or comparison."""
from pathlib import Path

from .harness import load_jsonl


# Reviewed additions are not overrides of historical case IDs. Keep an exact
# registry so missing/unowned additions fail just like unknown overlays.
CLAUDE_RESET_ADDITION_CASE_IDS = (
    'TG-OA-03.claude_reset_cedar_success_duplicate',
    'TG-OA-03.claude_reset_juniper_unconfirmed_duplicate',
    'TG-OA-03.claude_reset_stage_and_expiry_guard',
)
RELOGIN_ADDITION_CASE_IDS = ('TG-OA-04.relogin_start_cancel',)
OAUTH_ADDITION_CASE_IDS = CLAUDE_RESET_ADDITION_CASE_IDS + RELOGIN_ADDITION_CASE_IDS
# logBodyRetention (2026-10-21): the retention page gained the body-retention
# section and the plan preview no longer treats compaction space as a gate.
BODY_RETENTION_OVERRIDE_CASE_IDS = (
    'TG-SYS-05.001-menu-toggle-busy',
    'TG-SYS-05.002-menu-toggle-busy',
    'TG-SYS-05.006-first-cancel',
    'TG-SYS-05.007-input-cancel',
    'TG-SYS-05.010-plan-paging-cancel',
    'TG-SYS-05.011-commit',
    'TG-SYS-05.012-commit',
    'TG-SYS-05.013-commit',
    'TG-SYS-05.018-plan-empty-cancel',
    'TG-SYS-05.019-plan-preflight-failure',
)
BODY_RETENTION_ADDITION_CASE_IDS = ('TG-SYS-05.body_retention',)
# webUi (2026-10-22): the system-settings home gained exactly one row holding
# the 「🖥 WebUI」 entry; the new WebUI page is covered by reviewed additions.
WEBUI_OVERRIDE_CASE_IDS = (
    'TG-SYS-01.001-home-edit',
    'TG-SYS-01.002-home-send',
    'TG-SYS-08.002-concurrency-active',
    'TG-SYS-08.004-limiter-active',
    'TG-SYS-08.006-limiter-durations',
)
# Round 2: OpenAI-protocol API channels honour maxConcurrent (edit page label).
WEBUI_CHANNEL_OVERRIDE_CASE_IDS = ('TG-CH-04.edit-fields-success', 'TG-CH-02.brands-live-discovery-cancel')
WEBUI_OVERRIDE_IDS_BY_SEGMENT = {
    'system.jsonl': WEBUI_OVERRIDE_CASE_IDS,
    'channels_apikey.jsonl': WEBUI_CHANNEL_OVERRIDE_CASE_IDS,
}
WEBUI_ADDITION_CASE_IDS = ('TG-SYS-08.webui_wildcard', 'TG-SYS-08.webui_host')
# accountAccessBlocked (2026-11-05): the notification settings list gained exactly one
# event toggle (「账号被上游拒绝服务，已停用」) and the trace one toggle step.
ACCESS_BLOCK_OVERRIDE_CASE_IDS = ('TG-SYS-04.001-notifications',)
# request.upload.large (2026-11-20): the notification menu gained one event row.
UPLOAD_NOTICE_OVERRIDE_CASE_IDS = ('TG-SYS-04.001-notifications',)
# error.rule.matched (2026-11-20): the notification menu gained one event row.
ERROR_RULES_OVERRIDE_CASE_IDS = ('TG-SYS-04.001-notifications',)
SYSTEM_ADDITION_CASE_IDS = BODY_RETENTION_ADDITION_CASE_IDS + WEBUI_ADDITION_CASE_IDS
# v0.36.13: CCH explains native re-signing; channel protocol selection lists Gemini.
RELEASE_03613_MENU_OVERRIDE_IDS = {
    'system.jsonl': ('TG-SYS-03.003-cch',),
    'channels_apikey.jsonl': ('TG-CH-04.edit-fields-success',),
    'oauth.jsonl': ('TG-OA-SET-01.settings_toggles',),
}


def apply_release_03613_menu_overrides(segment: Path, overrides: list[dict]) -> list[dict]:
    expected_ids = RELEASE_03613_MENU_OVERRIDE_IDS.get(segment.name)
    if expected_ids is None:
        return overrides
    cases = load_jsonl(segment.parents[2] / 'release-0.36.13/overrides' / segment.name)
    if tuple(case['caseId'] for case in cases) != expected_ids:
        raise AssertionError('unexpected v0.36.13 menu overlay scope')
    return [case for case in overrides if case['caseId'] not in expected_ids] + cases


def apply_mcp_permission_menu_override(segment: Path, overrides: list[dict]) -> list[dict]:
    if segment.name != 'channels_apikey.jsonl':
        return overrides
    cases = load_jsonl(segment.parents[2] / 'mcp-permission-2026-12-15/overrides' / segment.name)
    expected = 'TG-AK-03.permission-complete'
    if [(c['caseId'], c['capabilityId']) for c in cases] != [(expected, 'TG-AK-03')]:
        raise AssertionError('unexpected MCP permission menu overlay scope')
    return [case for case in overrides if case['caseId'] != expected] + cases


def _load_system_additions(segment: Path, existing: list[dict]) -> list[dict]:
    body = load_jsonl(segment.parents[2] / 'log-body-retention-2026-10-21/additions/system.jsonl')
    webui = load_jsonl(segment.parents[2] / 'webui-2026-10-22/additions/system.jsonl')
    if (tuple(case['caseId'] for case in body) != BODY_RETENTION_ADDITION_CASE_IDS
            or tuple(case['caseId'] for case in webui) != WEBUI_ADDITION_CASE_IDS):
        raise AssertionError('current system addition case coverage differs')
    additions = body + webui
    ids = tuple(case['caseId'] for case in additions)
    if ids != SYSTEM_ADDITION_CASE_IDS:
        raise AssertionError('current system addition case coverage differs')
    if set(ids) & {case['caseId'] for case in existing}:
        raise AssertionError('current system addition replaces an existing case')
    if any(case['capabilityId'] != case['caseId'].split('.', 1)[0] for case in additions):
        raise AssertionError('current system addition changes capability ownership')
    return additions


def load_current_additions(segment: str | Path, existing: list[dict]) -> list[dict]:
    segment = Path(segment)
    if segment.name == 'system.jsonl':
        return _load_system_additions(segment, existing)
    if segment.name != 'oauth.jsonl':
        return []
    path = segment.parents[2] / 'claude-reset-2026-09-23/additions/oauth.jsonl'
    reset = load_jsonl(path)
    relogin = load_jsonl(segment.parents[2] / 'oauth-relogin-2026-10-18/additions/oauth.jsonl')
    if (tuple(case['caseId'] for case in reset) != CLAUDE_RESET_ADDITION_CASE_IDS
            or tuple(case['caseId'] for case in relogin) != RELOGIN_ADDITION_CASE_IDS):
        raise AssertionError('current OAuth addition case coverage differs')
    additions = reset + relogin
    ids = [case['caseId'] for case in additions]
    if tuple(ids) != OAUTH_ADDITION_CASE_IDS:
        raise AssertionError('current OAuth addition case coverage differs')
    if set(ids) & {case['caseId'] for case in existing}:
        raise AssertionError('current OAuth addition replaces an existing case')
    if any(case['capabilityId'] != case['caseId'].split('.', 1)[0] for case in additions):
        raise AssertionError('current OAuth addition changes capability ownership')
    return additions


def load_current_jsonl(segment: str | Path) -> list[dict]:
    segment = Path(segment)
    archived = load_jsonl(segment)
    overlay = segment.parents[2] / 'model-center-2026-09-13' / 'overrides' / segment.name
    overrides = load_jsonl(overlay) if overlay.exists() else []
    notification_overlay = segment.parents[2] / 'notification-2026-10-17' / 'overrides' / segment.name
    if notification_overlay.exists():
        additions = load_jsonl(notification_overlay)
        if [c['caseId'] for c in additions] != ['TG-SYS-04.001-notifications']:
            raise AssertionError('unexpected notification overlay scope')
        overrides = [c for c in overrides if c['caseId'] != 'TG-SYS-04.001-notifications'] + additions
    body_overlay = segment.parents[2] / 'log-body-retention-2026-10-21' / 'overrides' / segment.name
    if body_overlay.exists():
        body_cases = load_jsonl(body_overlay)
        if tuple(c['caseId'] for c in body_cases) != BODY_RETENTION_OVERRIDE_CASE_IDS:
            raise AssertionError('unexpected body-retention overlay scope')
        replaced = set(BODY_RETENTION_OVERRIDE_CASE_IDS)
        overrides = [c for c in overrides if c['caseId'] not in replaced] + body_cases
    webui_overlay = segment.parents[2] / 'webui-2026-10-22' / 'overrides' / segment.name
    if webui_overlay.exists():
        webui_cases = load_jsonl(webui_overlay)
        expected_ids = WEBUI_OVERRIDE_IDS_BY_SEGMENT.get(segment.name)
        if tuple(c['caseId'] for c in webui_cases) != expected_ids:
            raise AssertionError('unexpected webui overlay scope')
        replaced = set(expected_ids)
        overrides = [c for c in overrides if c['caseId'] not in replaced] + webui_cases
    access_overlay = segment.parents[2] / 'notification-2026-11-05' / 'overrides' / segment.name
    if access_overlay.exists():
        access_cases = load_jsonl(access_overlay)
        if tuple(c['caseId'] for c in access_cases) != ACCESS_BLOCK_OVERRIDE_CASE_IDS:
            raise AssertionError('unexpected account-access overlay scope')
        replaced = set(ACCESS_BLOCK_OVERRIDE_CASE_IDS)
        overrides = [c for c in overrides if c['caseId'] not in replaced] + access_cases
    upload_overlay = segment.parents[2] / 'upload-notice-2026-11-20' / 'overrides' / segment.name
    if upload_overlay.exists():
        upload_cases = load_jsonl(upload_overlay)
        if tuple(c['caseId'] for c in upload_cases) != UPLOAD_NOTICE_OVERRIDE_CASE_IDS:
            raise AssertionError('unexpected upload-notice overlay scope')
        replaced = set(UPLOAD_NOTICE_OVERRIDE_CASE_IDS)
        overrides = [c for c in overrides if c['caseId'] not in replaced] + upload_cases
    rules_overlay = segment.parents[2] / 'error-rules-2026-11-20' / 'overrides' / segment.name
    if rules_overlay.exists():
        rules_cases = load_jsonl(rules_overlay)
        if tuple(c['caseId'] for c in rules_cases) != ERROR_RULES_OVERRIDE_CASE_IDS:
            raise AssertionError('unexpected error-rules overlay scope')
        replaced = set(ERROR_RULES_OVERRIDE_CASE_IDS)
        overrides = [c for c in overrides if c['caseId'] not in replaced] + rules_cases
    guard_overlay = segment.parents[2] / 'apikey-guard-2026-12-15' / 'overrides' / segment.name
    if guard_overlay.exists():
        guard_cases = load_jsonl(guard_overlay)
        if [c['caseId'] for c in guard_cases] != ['TG-SYS-04.001-notifications']:
            raise AssertionError('unexpected API key guard overlay scope')
        overrides = [c for c in overrides if c['caseId'] != 'TG-SYS-04.001-notifications'] + guard_cases
    overrides = apply_release_03613_menu_overrides(segment, overrides)
    overrides = apply_mcp_permission_menu_override(segment, overrides)
    by_id = {case['caseId']: case for case in overrides}
    archived_ids = {case['caseId'] for case in archived}
    if len(by_id) != len(overrides):
        raise AssertionError('duplicate current TG override caseId')
    if set(by_id) - archived_ids:
        raise AssertionError(f'unknown current TG overrides: {sorted(set(by_id) - archived_ids)}')
    for case in overrides:
        original = next(row for row in archived if row['caseId'] == case['caseId'])
        if case['capabilityId'] != original['capabilityId']:
            raise AssertionError('current overlay changes capability identity')
    result = [by_id.get(case['caseId'], case) for case in archived]
    return result + load_current_additions(segment, result)
