"""The only file that knows which AI model is used.

Every agent calls ask(). To change provider, rewrite this file and nothing else.
"""
import base64
import json
import time
from dataclasses import dataclass, field

from pydantic import BaseModel, ValidationError

from . import config


class AgentError(Exception):
    """Shown to the person on the submission, with a button to try again."""


@dataclass
class Answer:
    data: BaseModel
    model: str
    seconds: float
    tokens_in: int
    tokens_out: int
    tool_calls: list = field(default_factory=list)

    def usage(self):
        return dict(model=self.model, seconds=round(self.seconds, 1), tokens_in=self.tokens_in, tokens_out=self.tokens_out)


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    run: callable       # returns text, or a list of {"text"} and {"image"} parts


WAITS = [5, 15, 30]     # seconds to wait when every model is busy
MAX_TURNS = 8
TIME_LIMIT = 230        # seconds for one agent's whole task, to stay inside Vercel's limit of 300
_working = {"model": None, "until": 0}      # the model that answered last goes first for the next five minutes


class Busy(Exception):
    """This model can't answer right now. Another one might."""


def ask(instructions, parts, answer: type[BaseModel], tools=(), thinking="low", check=None):
    """Sends text and pictures to Gemini and returns an answer that fits the given shape.

    check(data) may return a list of mistakes. The agent then gets one chance to put them right.
    With tools, the agent may call them as often as it needs, up to MAX_TURNS, before it answers.
    Gemini's models are often too busy to answer, so if one is, the next in the list does the whole task instead.
    """
    deadline = time.time() + TIME_LIMIT
    for wait in [*WAITS, None]:
        models = sorted(config.GEMINI_MODELS, key=lambda m: not (m == _working["model"] and time.time() < _working["until"]))
        for model in models:
            if time.time() > deadline - 15:
                break
            try:
                done = _converse(model, instructions, parts, answer, tools, thinking, deadline, check)
                if model != _working["model"] or time.time() > _working["until"]:
                    _working.update(model=model, until=time.time() + 300)
                return done
            except Busy as error:
                last = error
        if wait is None or time.time() + wait > deadline - 15:
            raise AgentError(f"Gemini is too busy, or its free limit is used up. Wait a minute and try again. ({last})")
        time.sleep(wait)


def _converse(model, instructions, parts, answer, tools, thinking, deadline, check):
    started, tokens_in, tokens_out, calls = time.time(), 0, 0, []
    history = [{"type": "user_input", "content": [_part(p) for p in parts]}]
    request = dict(
        model=model, system_instruction=instructions, store=False,   # store=False: Google keeps no copy of the conversation
        generation_config={"thinking_level": thinking, "max_output_tokens": 60_000},
        response_format={"type": "text", "mime_type": "application/json", "schema": _flat(answer.model_json_schema())})
    if tools:
        request["tools"] = [{"type": "function", "name": t.name, "description": t.description, "parameters": t.parameters} for t in tools]
    by_name, retried = {t.name: t for t in tools}, False

    for turn in range(MAX_TURNS):
        if turn == MAX_TURNS - 2 and calls:        # enough looking: take the tools away and ask for the answer
            request.pop("tools", None)
            history.append({"type": "user_input", "content": [{"type": "text", "text": "You have used your tools enough. Give your final answer now."}]})
        reply = _send({**request, "input": history}, max(10, min(100, deadline - time.time())))
        if reply.usage:
            tokens_in += reply.usage.total_input_tokens or 0
            tokens_out += (reply.usage.total_output_tokens or 0) + (reply.usage.total_thought_tokens or 0)
        steps = reply.steps or []
        wanted = [s for s in steps if s.type == "function_call"]
        if wanted:
            history += [s.model_dump(exclude_none=True) for s in steps]
            for call in wanted:
                calls.append({"tool": call.name, "arguments": call.arguments})
                history.append(_run(by_name.get(call.name), call))
            continue
        try:
            data = answer.model_validate_json(reply.output_text or "")
        except ValidationError as error:
            if retried:
                raise AgentError(f"The agent's answer didn't fit the expected shape ({reply.status}).") from error
            retried = True
            continue
        mistakes = check(data) if check and not retried else []
        if not mistakes:
            return Answer(data, model, time.time() - started, tokens_in, tokens_out, calls)
        retried = True
        history += [s.model_dump(exclude_none=True) for s in steps]
        history.append({"type": "user_input", "content": [{"type": "text", "text": "Code checked your answer and found mistakes. Correct them and give the whole answer again:\n- " + "\n- ".join(mistakes)}]})
    raise AgentError("The agent used too many steps without finishing.")


def _run(tool, call):
    try:
        if tool is None:
            raise ValueError(f"There is no tool called {call.name}")
        result, failed = tool.run(**call.arguments), False
    except Exception as error:      # the agent is told what went wrong and can try differently
        result, failed = f"That didn't work: {error}", True
    result = [{"text": result}] if isinstance(result, str) else result
    return {"type": "function_result", "name": call.name, "call_id": call.id, "is_error": failed, "result": [_part(p) for p in result]}


def _send(request, seconds):
    from google import genai
    from google.genai import types
    client = genai.Client(api_key=config.GEMINI_API_KEY, http_options=types.HttpOptions(retry_options=types.HttpRetryOptions(attempts=1)))     # ask() does the retrying
    try:
        return client.interactions.create(**request, timeout=seconds)
    except Exception as error:
        code = getattr(error, "status_code", None) or getattr(error, "code", None)
        if code in (404, 429, 500, 502, 503, 504) or "timeout" in type(error).__name__.lower():      # 404: Google has retired the model
            raise Busy(f"{request['model']}: {code or 'no answer in time'}, {str(error)[:200]}") from error
        reason = {400: "Gemini refused the request.", 401: "The Gemini key isn't valid.", 403: "The Gemini key isn't allowed to do this."}
        raise AgentError(f"{reason.get(code, 'Gemini could not be reached.')} ({type(error).__name__}: {str(error)[:300]})") from error


def _part(p):
    if "image" in p:
        return {"type": "image", "mime_type": "image/jpeg", "data": base64.b64encode(p["image"]).decode(), "resolution": p.get("resolution", "high")}
    return {"type": "text", "text": p["text"]}


def _flat(schema):
    """Writes nested shapes out in full, because not every provider follows references."""
    parts = schema.pop("$defs", {})

    def walk(node):
        if isinstance(node, dict):
            if "$ref" in node:
                return walk(parts[node["$ref"].split("/")[-1]])
            return {k: walk(v) for k, v in node.items() if k != "title" or not isinstance(v, str)}
        return [walk(v) for v in node] if isinstance(node, list) else node
    return walk(json.loads(json.dumps(schema)) if not parts else schema)
