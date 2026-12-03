"""What every moka command does first: the TUI, ``moka list``, ``moka prompt``."""

from __future__ import annotations


def prepare(workspace: str) -> list[str]:
    """Bring the config up to date and load it; return the notes to show
    (config migrated, keys added, syncs skipped). Load errors are left in
    ``settings.config.load_errors``."""
    from moka_code import projects, prompts, settings
    from moka_code.harness import roles

    # Before anything creates ~/.config/moka: carry the pre-rename config over.
    migration_notice = settings.migrate_legacy_config_dir()
    roles.ensure_roles_dir()
    projects.seed_default_sandbox(workspace)
    prompts.seed_global_prompts()
    # Insert commented lines for newly added config keys (and drop retired ones)
    # in existing files, then reload so the fresh file is what moka sees.
    changed = settings.sync_config_files()
    notes = [migration_notice] if migration_notice else []
    if changed:
        notes.append(f"config: new settings added to {', '.join(changed)} "
                     f"→ /config {changed[0]}")
    for section, reason in settings.config.last_sync_skips:
        notes.append(f"config {section}: sync skipped ({reason})")
    settings.reload_config()
    return notes
