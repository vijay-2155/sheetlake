"""The box's web API. Any app, in any language, talks to the lake through this. Interactive docs are at /docs."""
import hmac
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field

from . import blueprint, review
from .lake import MAX_FILE, Lake, LakeError


class Edit(BaseModel):
    data: dict
    version: int | None = None


class New(BaseModel):
    data: dict
    lake_id: str | None = None


class Fix(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preview: bool = False
    heading_row: int | None = Field(None, description="Excel row number, or null when there is no heading")
    columns: str | None = Field(None, description="Such as B:G")
    first_row: int | None = Field(None, ge=1)
    last_row: int | None = Field(None, ge=1)
    not_a_table: bool | None = None
    question: str | None = Field(None, min_length=10, max_length=1000, description="Something a person should still answer")
    names: dict[str, str | dict[str, str]] | None = None
    replaces: list[str] | None = None
    join: bool | None = None
    tab_field: str | None = Field(None, description="Joins tabs that are one list. The field that will hold the tab's name, such as branch or month")
    keep: str | None = None


class Why(BaseModel):
    why: str = Field(min_length=3, max_length=1000)
    also: list[str] = Field([], description="Other issue ids with the same answer")


class Question(BaseModel):
    question: str = Field(min_length=10, max_length=1000)
    also: list[str] = Field([], description="Other issue ids that this question covers")


class Keep(BaseModel):
    keep: str


def utc(t):
    return t.astimezone(timezone.utc).replace(tzinfo=None) if t and t.tzinfo else t


def make_app(folder=None, key=None, model=None, blueprint_key=None, agent_key=None):
    folder, key = folder or os.environ.get("LAKE_FOLDER", "/lake"), key or os.environ.get("LAKE_KEY", "")
    if len(key) < 16:
        raise SystemExit("Set LAKE_KEY to a secret of at least 16 characters. Apps send it as 'Authorization: Bearer <key>'.")

    blueprint_key = blueprint_key or os.environ.get("LAKE_BLUEPRINT_KEY", "")
    agent_key = agent_key or os.environ.get("LAKE_AGENT_KEY", "")
    keys = [k for k in (key, blueprint_key, agent_key) if k]
    if min(map(len, keys)) < 16 or len(set(keys)) < len(keys):
        raise SystemExit("LAKE_BLUEPRINT_KEY and LAKE_AGENT_KEY must be at least 16 characters, and every key different.")

    @asynccontextmanager
    async def life(app):
        app.state.lake = Lake(folder, model)
        yield
        app.state.lake.close()

    def signed_in(authorization: Annotated[str, Header()] = ""):
        if not hmac.compare_digest(authorization.encode(), f"Bearer {key}".encode()):
            raise HTTPException(401, "Wrong or missing key.")

    def may_see_blueprint(authorization: Annotated[str, Header()] = ""):
        if not blueprint_key or not hmac.compare_digest(authorization.encode(), f"Bearer {blueprint_key}".encode()):
            signed_in(authorization)

    def reviewer(authorization: Annotated[str, Header()] = ""):
        """True for a person with the full key, False for an agent with the limited one."""
        if agent_key and hmac.compare_digest(authorization.encode(), f"Bearer {agent_key}".encode()):
            return False
        signed_in(authorization)
        return True

    Person = Annotated[bool, Depends(reviewer)]
    app = FastAPI(title="SheetLake", lifespan=life)
    guard = [Depends(signed_in)]
    lake = lambda: app.state.lake
    Actor = Annotated[str, Header(alias="X-Actor", description="Who is making the change. Saved in the history.")]

    @app.exception_handler(LakeError)
    def refused(_, e):
        return JSONResponse({"detail": str(e)}, e.status)

    @app.get("/health")
    def health():
        lake().rows("SELECT 1")
        return {"ok": True}

    @app.get("/guide", response_class=PlainTextResponse, summary="How to build an app on this lake, for coding agents and developers")
    def guide():
        return Path(__file__).with_name("guide.md").read_text()

    @app.get("/task", response_class=PlainTextResponse, summary="The checking task for an AI agent: fix what is clear, flag the rest")
    def task():
        return Path(__file__).with_name("task.md").read_text()

    @app.get("/issues", summary="What the engine was not sure about. status=flagged lists the questions waiting for a person")
    def issues(person: Person, status: str = "open"):
        return review.listed(lake(), status)

    @app.get("/issues/{issue_id}", summary="One issue with the Excel rows behind it")
    def issue(issue_id: str, person: Person, start: Annotated[int | None, Query(ge=1)] = None, count: Annotated[int, Query(ge=1, le=100)] = 15):
        return review.show(lake(), issue_id, start, count)

    @app.post("/issues/{issue_id}/fix", summary="Correct it. Send preview: true first")
    def fix(issue_id: str, body: Fix, person: Person, x_actor: Actor = "unknown"):
        return review.fix(lake(), issue_id, body.model_dump(exclude_unset=True), x_actor, person)

    @app.post("/issues/{issue_id}/close", summary="Nothing is wrong")
    def close(issue_id: str, body: Why, person: Person, x_actor: Actor = "unknown"):
        return review.close(lake(), issue_id, body.why, x_actor, body.also)

    @app.post("/issues/{issue_id}/flag", summary="Ask the people who run this lake")
    def flag(issue_id: str, body: Question, person: Person, x_actor: Actor = "unknown"):
        return review.flag(lake(), issue_id, body.question, x_actor, body.also)

    @app.get("/blueprint", dependencies=[Depends(may_see_blueprint)], summary="What the lake holds, with made-up rows instead of real ones")
    def show_blueprint(rows: Annotated[int, Query(ge=0, le=1000)] = 3):
        return blueprint.build(lake(), rows)

    @app.post("/files", dependencies=guard, summary="Add an Excel file: send its bytes as the request body")
    async def add_file(request: Request, name: str, modified: datetime | None = None, preview: bool = False, newest_wins: bool = False, x_actor: Actor = "unknown"):
        """preview=true changes nothing and returns the records as they would be. newest_wins=true answers this file's questions in its favour."""
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_FILE:
                raise HTTPException(413, f"Files can be up to {MAX_FILE >> 20} MB.")
        return await run_in_threadpool(lake().add_file, name, bytes(body), x_actor, utc(modified), preview, newest_wins)

    @app.get("/files", dependencies=guard)
    def files():
        return lake().files()

    @app.get("/datasets", dependencies=guard, summary="What is in the lake. search='phone' finds datasets with phone numbers")
    def datasets(search: str | None = None):
        return lake().catalog(search)

    @app.put("/datasets/{name}", dependencies=guard, summary="Make an empty dataset for records your app sends. Safe to repeat")
    def add_dataset(name: str):
        return lake().add_dataset(name)

    @app.get("/datasets/{name}/records", dependencies=guard, summary="Read records. Add field=value to filter, as_of=time to see the past")
    def records(name: str, request: Request, limit: Annotated[int, Query(ge=1, le=1000)] = 100, offset: Annotated[int, Query(ge=0)] = 0, as_of: datetime | None = None):
        where = {k: v for k, v in request.query_params.items() if k not in ("limit", "offset", "as_of")}
        return lake().records(name, limit, offset, where, utc(as_of))

    @app.post("/datasets/{name}/records", dependencies=guard, status_code=201)
    def create(name: str, body: New, x_actor: Actor = "unknown"):
        return lake().create(name, body.data, x_actor, body.lake_id)

    @app.get("/records/{lake_id}", dependencies=guard)
    def get(lake_id: str):
        return lake().get(lake_id)

    @app.patch("/records/{lake_id}", dependencies=guard, summary="Change some fields. Send the version you read to avoid overwriting someone else")
    def edit(lake_id: str, body: Edit, x_actor: Actor = "unknown"):
        return lake().edit(lake_id, body.data, x_actor, body.version)

    @app.delete("/records/{lake_id}", dependencies=guard, status_code=204, summary="Delete. It can be restored")
    def delete(lake_id: str, version: int | None = None, x_actor: Actor = "unknown"):
        lake().delete(lake_id, x_actor, version)

    @app.post("/records/{lake_id}/restore", dependencies=guard)
    def restore(lake_id: str, x_actor: Actor = "unknown"):
        return lake().restore(lake_id, x_actor)

    @app.post("/records/{lake_id}/erase", dependencies=guard, summary="Erase for good, history included. Cannot be undone")
    def erase(lake_id: str, delete_files: bool = False, x_actor: Actor = "unknown"):
        return lake().erase(lake_id, x_actor, delete_files)

    @app.get("/records/{lake_id}/history", dependencies=guard)
    def history(lake_id: str):
        return lake().history(lake_id)

    @app.get("/changes", dependencies=guard, summary="Every change after a number, for keeping an app in step")
    def changes(since: int = 0, limit: Annotated[int, Query(ge=1, le=5000)] = 500):
        return lake().feed(since, limit)

    @app.get("/conflicts", dependencies=guard, summary="Values where a newer Excel and an app edit disagree")
    def conflicts():
        return lake().conflicts()

    @app.post("/conflicts/{conflict_id}", dependencies=guard)
    def resolve(conflict_id: str, body: Keep, x_actor: Actor = "unknown"):
        return lake().resolve(conflict_id, body.keep, x_actor)

    return app
