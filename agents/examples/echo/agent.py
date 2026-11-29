"""Example agent: replies to a text message posted to /hooks/echo. Copy this folder to start a new agent."""
from agno.agent import Agent
from fastapi import APIRouter, Form


def build(ctx):
    return Agent(
        name="echo",
        model=ctx.model(),
        instructions="Repeat the user's message back in one short, friendly sentence.",
        telemetry=False,
    )


def router(ctx, agent):
    r = APIRouter()

    @r.post("")
    async def run(text: str = Form(...), session_id: str | None = Form(None)):
        out = await agent.arun(text, session_id=session_id)
        return {"run_id": out.run_id, "session_id": out.session_id, "reply": out.content}

    return r
