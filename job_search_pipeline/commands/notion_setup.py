"""Create the Notion database the sync writes to: `uv run job-search notion-setup --parent PAGE`.

PAGE is the link or id of a Notion page shared with the integration. The database's properties come from
outputs/notion.py, the names the sync uses. The new id is saved to config.json when none is set there yet;
replacing one takes --save. config.json is copied to config.json.bak first.
"""
import argparse
import os
import re
import sys
from urllib.parse import parse_qs, urlparse

from job_search_pipeline.commands.setup import config_path, save_config

DATABASE_TITLE = "Job Prospects"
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


def _create_database(sync, page_id):
    """(the new database, None) or (None, what went wrong and the fix)."""
    body = {"parent": {"type": "page_id", "page_id": page_id},
            "title": [{"type": "text", "text": {"content": DATABASE_TITLE}}],
            "properties": sync.database_schema()}
    try:
        res = sync._session.post(f"{sync.NOTION_API}/databases", headers=sync._notion_headers(), json=body,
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


def _save_database_id(path, new_id):
    """Write notion.database_id, re-reading the config under the lock the sync takes to save its Callout id."""
    from job_search_pipeline.core.config import load_json
    from job_search_pipeline.core.locks import state_lock
    with state_lock():
        config = load_json(path)
        if not isinstance(config, dict):
            raise OSError("the file is no longer readable")
        config["notion"] = {**(config.get("notion") or {}), "database_id": new_id}
        return save_config(path, config)


def _create(sync, page_id, save):
    from job_search_pipeline.core.config import load_json
    path = config_path()
    has_config = os.path.exists(path)
    config = load_json(path) if has_config else {}
    if not isinstance(config, dict):
        return _error(f"Error: fix {path} first. Nothing was created.")
    if save and not has_config:
        return _error(f"Error: no config at {path} to save to. Run `uv run job-search setup` first, or leave out "
                      "--save to only print the id. Nothing was created.")
    notion = config.get("notion") or {}
    old_id = notion.get("database_id")

    database, problem = _create_database(sync, page_id)
    if problem:
        return _error(problem)
    new_id = database["id"]
    print(f"Created the Notion database \"{DATABASE_TITLE}\": {database.get('url') or ''}\nDatabase id: {new_id}")

    if not has_config:
        print(f"\nNot saved: there is no config at {path} yet. Put this line in .env, or set notion.database_id "
              f"once `uv run job-search setup` has made one:\n  NOTION_DATABASE_ID=\"{new_id}\"")
        return 0
    if old_id and not save:
        print(f"\nNot saved: {path} already syncs to {old_id}. To switch, set notion.database_id to the new id "
              "there (running this again would create another database).")
        return 0
    try:
        backup = _save_database_id(path, new_id)
    except OSError as e:
        return _error(f"Error: could not save the id to {path}: {e}\nSet notion.database_id to {new_id} yourself.")
    print(f"\nSaved to {path} (previous version in {os.path.basename(backup)}).")
    if old_id:
        print(f"It replaces {old_id}, which was left as it is in Notion.")
    if notion.get("summary_block_id"):
        print("Note: the run summary still goes to the old Callout. Set notion.summary_block_id to \"\" to get a "
              "new one below this database.")
    env_id = os.environ.get("NOTION_DATABASE_ID")
    if env_id:
        print(f"Note: NOTION_DATABASE_ID is set to {env_id} in .env or your shell and wins over config.json. "
              "Change or remove it to use the new database.")
    return 0


def _parse_args(argv):
    parser = argparse.ArgumentParser(
        prog="job-search notion-setup",
        description="Create the Notion database that matches are synced to, with every property the sync needs. "
                    "Needs NOTION_TOKEN (in .env) and a page shared with that integration.",
    )
    parser.add_argument("--parent", metavar="PAGE", required=True,
                        help="link or id of the Notion page to create the database on (quote links)")
    parser.add_argument("--save", action="store_true",
                        help="save the new id even when config.json already has a notion.database_id (it is saved "
                             "without this flag when there is none)")
    return parser, parser.parse_args(argv)


def main(argv=None):
    parser, args = _parse_args(sys.argv[1:] if argv is None else argv)
    page_id = notion_id(args.parent)
    if not page_id:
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
    return _create(sync, page_id, args.save)


if __name__ == "__main__":
    from job_search_pipeline.core.env import load_env_files
    load_env_files()
    sys.exit(main())
