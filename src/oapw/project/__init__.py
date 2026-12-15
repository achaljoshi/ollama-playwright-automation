"""Projects — one profile per application under test, so oapw works for any project.

A project is a folder under ``$OAPW_HOME/projects/<slug>/`` (default ``~/.oapw``):

    project.toml   name, environments (+ which are production), personas, knowledge sources
    data/          the project's own knowledge base, cache, team board, evidence (unless data_dir is set)

Secrets never go in project.toml: persona passwords and API tokens live in the OS keyring.

Activating a project (CLI ``--project`` / the web app's project picker) points the whole framework
at that project's data folder and environments.
"""

from oapw.project.profile import (
    BugConfig,
    ConnectorConfig,
    DataRecipe,
    DataRequest,
    NotifyConfig,
    notify_secret,
    set_notify_secret,
    LoginConfig,
    Role,
    StoriesConfig,
    connector_secret,
    set_connector_secret,
    Environment,
    KnowledgeSources,
    Persona,
    Project,
    ProjectError,
    RepoSource,
    activate,
    active_slug,
    create,
    current,
    delete_persona_secret,
    get,
    has_persona_secret,
    home,
    import_from_dotenv,
    list_projects,
    persona_secret,
    save,
    set_active,
    set_persona_secret,
)

__all__ = [
    "BugConfig", "ConnectorConfig", "DataRecipe", "DataRequest", "NotifyConfig", "notify_secret", "set_notify_secret", "LoginConfig", "Role", "StoriesConfig", "connector_secret", "set_connector_secret",
    "Environment", "KnowledgeSources", "Persona", "Project", "ProjectError", "RepoSource",
    "activate", "active_slug", "create", "current", "delete_persona_secret", "get",
    "has_persona_secret", "home", "import_from_dotenv", "list_projects", "persona_secret", "save",
    "set_active", "set_persona_secret",
]
