"""Create the Notion database the sync writes to: `uv run job-search notion-setup --parent PAGE`. With `--tracker`,
create the application tracker that `job-search outcomes` reads instead.

PAGE is the link or id of a Notion page shared with the integration. The database's properties come from
outputs/notion.py, the names the sync uses (the tracker's from tracker.py). The new id is saved to config.json when none is set there yet;
replacing one takes --save. config.json is copied to config.json.bak first. `--check` compares the configured
database with the same names and types, and changes nothing.
"""
import argparse
import os
import re
import sys
from typing import NamedTuple
from urllib.parse import parse_qs, urlparse

from job_search_pipeline.commands.setup import config_path, save_config


class Target(NamedTuple):
    """A database this command can create, and the setting that holds its id."""
    title: str
    section: str
    key: str
    in_use: str  # what the pipeline does with the one already set
    env: str  # the variable that wins over the setting, if there is one

    @property
    def setting(self):
        return f"{self.section}.{self.key}"


PROSPECTS = Target("Job Prospects", "notion", "database_id", "already syncs to", "NOTION_DATABASE_ID")
TRACKER = Target("Application Tracker", "outcomes", "tracker_database_id", "already reads applications from", "")
# What Notion's own menus call each property type
TYPE_LABELS = {"title": "Title", "rich_text": "Text", "url": "URL", "date": "Date", "checkbox": "Checkbox"}
_ID_RE = re.compile(r"(?<![0-9a-f])([0-9a-f]{8})-?([0-9a-f]{4})-?([0-9a-f]{4})-?([0-9a-f]{4})-?([0-9a-f]{12})$")


def notion_id(text):
    """The dashed id in a Notion id or link, or None. A link to a page opened beside a database names the
    page in `p=`; otherwise the id ends the path (`v=` is only a view)."""
    text = text.strip()
    if "/" in text:
        url = urlparse(text)
        text = parse_qs(url.query).get("p", [url.path.rstrip("/").rsplit("/", 1)[-1]])[0]
    match = _ID_RE.search(text.lower())
    return "-".join(match.groups()) if match else None


def _error(message):
    print(message, file=sys.stderr)
    return 1


def _api_message(res):
    """Notion's own explanation of an error, or the start of a reply that isn't its JSON."""
    try:
        return res.json().get("message") or res.text[:200]
    except (ValueError, AttributeError):
        return res.text[:200]


def _refusal(res, what, capability):
    """What to tell the person when Notion did not accept a request about `what` (a page or a database), or
    None when it did."""
    if res.status_code in (200, 201):
        return None
    if res.status_code == 401:
        return "Error: the token was rejected (401); copy it again from notion.so/my-integrations."
    if res.status_code == 403:
        return (f"Error: Notion refused (403): {_api_message(res)}\nGive the integration the \"{capability}\" "
                "capability at notion.so/my-integrations.")
    if res.status_code == 404:
        return (f"Error: {what} not found (404). Check the link or id, and share the {what} with your integration: "
                f"open the {what}, then ··· menu > Connections.")
    return f"Error: Notion answered {res.status_code}: {_api_message(res)}"


def _schema(sync, target):
    if target is TRACKER:
        from job_search_pipeline.tracker import database_schema
        return database_schema()
    return sync.database_schema()


def _create_database(sync, page_id, target):
    """(the new database, None) or (None, what went wrong and the fix)."""
    body = {"parent": {"type": "page_id", "page_id": page_id},
            "title": [{"type": "text", "text": {"content": target.title}}],
            "properties": _schema(sync, target)}
    try:
        res = sync.session.post(f"{sync.NOTION_API}/databases", headers=sync.notion_headers(), json=body,
                                 timeout=sync.REQUEST_TIMEOUT)
    except sync.requests.ReadTimeout:
        return None, ("Notion did not answer in time. The database may still have been created: look at the page "
                      "before trying again.")
    except sync.requests.RequestException as e:
        return None, f"Error: could not reach the Notion API: {e}"
    if problem := _refusal(res, "page", "Insert content"):
        return None, problem
    try:
        database = res.json()
        if database["id"]:
            return database, None
    except (ValueError, KeyError, TypeError):
        pass
    return None, "Error: unexpected reply from Notion. Look at the page before trying again: the database may exist."


def _save_database_id(path, new_id, target):
    """Write the target's setting, re-reading the config under the lock the sync takes to save its Callout id."""
    from job_search_pipeline.core.config import load_json
    from job_search_pipeline.core.locks import state_lock
    with state_lock():
        config = load_json(path)
        if not isinstance(config, dict):
            raise OSError("the file is no longer readable")
        config[target.section] = {**(config.get(target.section) or {}), target.key: new_id}
        return save_config(path, config)


def _create(sync, page_id, save, target):
    from job_search_pipeline.core.config import load_json
    path = config_path()
    has_config = os.path.exists(path)
    config = load_json(path) if has_config else {}
    if not isinstance(config, dict):
        return _error(f"Error: fix {path} first. Nothing was created.")
    if save and not has_config:
        return _error(f"Error: no config at {path} to save to. Run `uv run job-search setup` first, or leave out "
                      "--save to only print the id. Nothing was created.")
    settings = config.get(target.section) or {}
    old_id = settings.get(target.key)

    database, problem = _create_database(sync, page_id, target)
    if problem:
        return _error(problem)
    new_id = database["id"]
    print(f"Created the Notion database \"{target.title}\": {database.get('url') or ''}\nDatabase id: {new_id}")

    if not has_config:
        env_line = f"Put this line in .env, or set {target.setting}" if target.env else f"Set {target.setting} to the id"
        print(f"\nNot saved: there is no config at {path} yet. {env_line} once `uv run job-search setup` has made one"
              + (f":\n  {target.env}=\"{new_id}\"" if target.env else "."))
        return 0
    if old_id and not save:
        print(f"\nNot saved: {path} {target.in_use} {old_id}. To switch, set {target.setting} to the new id "
              "there (running this again would create another database).")
        return 0
    try:
        backup = _save_database_id(path, new_id, target)
    except OSError as e:
        return _error(f"Error: could not save the id to {path}: {e}\nSet {target.setting} to {new_id} yourself.")
    print(f"\nSaved to {path} (previous version in {os.path.basename(backup)}).")
    if old_id:
        print(f"It replaces {old_id}, which was left as it is in Notion.")
    if target is TRACKER:
        print("Add a row for each application and keep its stage up to date. `uv run job-search outcomes` then shows "
              "which kinds of application lead to interviews.")
        return 0
    if settings.get("summary_block_id"):
        print("Note: the run summary still goes to the old Callout. Set notion.summary_block_id to \"\" to get a "
              "new one below this database.")
    env_id = os.environ.get("NOTION_DATABASE_ID")
    if env_id:
        print(f"Note: NOTION_DATABASE_ID is set to {env_id} in .env or your shell and wins over config.json. "
              "Change or remove it to use the new database.")
    return 0


def audit(sync, kinds):
    """(problems, notes) for a database whose properties are `kinds` (name -> Notion type), each with its fix.
    Notes are the optional properties it lacks: the sync works without them."""
    problems, notes = [], []
    title_column = next((name for name, kind in kinds.items() if kind == "title"), "")
    for name, spec in sync.database_schema().items():
        kind, actual = next(iter(spec)), kinds.get(name)
        label = TYPE_LABELS[kind]
        if actual == kind:
            continue
        if kind == "title":  # a database always has exactly one, so it can only be renamed
            rename = f'rename the title column "{title_column}" to "{name}"'
            problems.append(f'"{name}" is missing: {rename}' if actual is None else
                            f'"{name}" is {actual}, not the title column: rename or delete it, then {rename}')
        elif actual == "title":
            problems.append(f'"{name}" is the title column: rename that column, then add a property "{name}" '
                            f"with type {label}")
        elif actual is not None:
            problems.append(f'"{name}" is {actual}: change its type to {label}')
        elif name in sync.NOTION_PROPERTIES:
            problems.append(f'"{name}" is missing: add a property with that name and type {label}')
        else:
            notes.append(f'"{name}" ({label})')
    return problems, notes


def _check(sync):
    database_id = sync.DEFAULT_DB_ID
    if not database_id:
        return _error("Error: no database to check: NOTION_DATABASE_ID and notion.database_id are both empty. "
                      "Create one with `uv run job-search notion-setup --parent PAGE`.")
    try:
        res = sync.session.get(f"{sync.NOTION_API}/databases/{database_id}", headers=sync.notion_headers(),
                                timeout=sync.REQUEST_TIMEOUT)
    except sync.requests.RequestException as e:
        return _error(f"Error: could not reach the Notion API: {e}")
    if problem := _refusal(res, "database", "Read content"):
        return _error(problem)
    try:
        kinds = {name: spec["type"] for name, spec in res.json()["properties"].items()}
    except (ValueError, KeyError, TypeError, AttributeError):
        return _error("Error: unexpected reply from Notion; try again.")

    problems, notes = audit(sync, kinds)
    if problems:
        print(f"Database {database_id} needs {len(problems)} change(s) in Notion:")
        for problem in problems:
            print(f"  ✗ {problem}")
    else:
        print(f"Database {database_id} has every property the sync needs.")
    if notes:
        print(f"Optional, not there: {', '.join(notes)}. See docs/outputs.md for what they add.")
    return 1 if problems else 0


def _parse_args(argv):
    parser = argparse.ArgumentParser(
        prog="job-search notion-setup",
        description="Create the Notion database that matches are synced to, with every property the sync needs, "
                    "or check the one you have. Needs NOTION_TOKEN (in .env) and a page shared with that integration.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--parent", metavar="PAGE",
                      help="link or id of the Notion page to create the database on (quote links)")
    mode.add_argument("--check", action="store_true",
                      help="list the properties the configured database is missing or has with the wrong type, and "
                           "how to fix each; changes nothing and exits 1 if there are any")
    parser.add_argument("--tracker", action="store_true",
                        help="with --parent: create an application tracker for `job-search outcomes` instead, one row "
                             "per application, with the property and stage names your config uses")
    parser.add_argument("--save", action="store_true",
                        help="with --parent: save the new id even when config.json already has one "
                             "(it is saved without this flag when there is none)")
    args = parser.parse_args(argv)
    if args.check and args.save:
        parser.error("--save only goes with --parent")
    if args.check and args.tracker:
        parser.error("--tracker only goes with --parent; `uv run job-search --check` checks the tracker you have")
    return parser, args


def main(argv=None):
    parser, args = _parse_args(sys.argv[1:] if argv is None else argv)
    page_id = None if args.check else notion_id(args.parent)
    if not args.check and not page_id:
        parser.error("--parent needs a Notion page link or its 32-character id")
    try:
        import job_search_pipeline.outputs.notion as sync
    except re.error as e:  # it imports the rules, which compile the config's regexes
        return _error(f"A pattern in config.json is not a valid regular expression ({e}).\n"
                      "Run `uv run job-search --check` to see which setting.")
    try:
        sync.get_notion_token()
    except RuntimeError:
        return _error("Error: no Notion token. Create an integration at notion.so/my-integrations and set "
                      "NOTION_TOKEN in .env.")
    return _check(sync) if args.check else _create(sync, page_id, args.save, TRACKER if args.tracker else PROSPECTS)


if __name__ == "__main__":
    from job_search_pipeline.core.env import load_env_files
    load_env_files()
    sys.exit(main())
