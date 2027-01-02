# ruff: noqa: A002 (the `id` path parameter keeps Accounted's [id])
"""The question list in the app (ports of src/app/api/questions/**): every member reads it, a writer answers it. 409 COMPANY_QUESTIONS_OFF for a
company the list is not switched on for.

GET  /questions              the open questions, the oldest first, each with the records it rests on as readable lines; then the questions
                             answered in the last 90 days, each with `answered`; then those closed as settled, each with `settled`. An ended
                             question carries `operations`: the staged operations linked to it
POST /questions/{id}/answer  one of its options (`option_id`) or the person's own words (`text`): the question and the answer are saved as one
                             fact, and the question is marked answered with it. Answers the sentence that was saved
POST /questions/{id}/close   without an answer: `dont_know` when the person cannot say, `not_relevant` when they do not want it asked
POST /questions/{id}/reopen  undo an answer or a close made in the app: only the person who ended it, within ten minutes; otherwise 409
                             COMPANY_QUESTION_UNDO_REFUSED
"""

from typing import Annotated

from fastapi import Request
from starlette.responses import JSONResponse, Response

from api.agent.locale_cookie import locale_from_cookies
from api.agent.questions.person_answers import APP_ANSWER_MAX, APP_DOOR, AppCloseReason, answer_as_person, close_as_person, list_question_page, reopen_question
from api.agent.questions.types import MAX_OPTION_ID
from api.agent.router import router
from api.common.js_json import to_js_value
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import OMIT, RefineCtx, ZString, max_len, min_len, trim, zod_refine
from api.corporate.strict import StrictBody


class AnswerBody(StrictBody):
  option_id: Annotated[ZString, trim(), min_len(1), max_len(MAX_OPTION_ID)] = OMIT
  text: Annotated[ZString, trim(), min_len(1), max_len(APP_ANSWER_MAX)] = OMIT

  @zod_refine
  def _one_answer(self) -> None:
    ctx = RefineCtx()
    if (self.option_id is OMIT) == (self.text is OMIT):
      ctx.add("Ange antingen ett svarsalternativ eller ett eget svar.")
    ctx.done()


class CloseBody(StrictBody):
  reason: AppCloseReason


@router.get("/questions", summary="The company's questions", response_model=None)
@with_route_context("questions.list")
async def list_company_questions(ctx: RouteContext) -> Response:
  return JSONResponse({"data": to_js_value(await list_question_page(ctx.session, ctx.company_id))})


@router.post("/questions/{id}/answer", summary="Answer a question", response_model=None)
@with_route_context("questions.answer", require_write=True)
async def answer_company_question(request: Request, ctx: RouteContext, id: str) -> Response:
  try:
    body = await validate_body(request, AnswerBody, log=ctx.log, operation="questions.answer")
  except ValidationFailed as failed:
    return failed.response
  answered = await answer_as_person(
    ctx.session,
    company_id=ctx.company_id,
    question_id=id,
    option_id=body.option_id,
    text=body.text,
    user_id=ctx.user.id,
    locale=locale_from_cookies(request),
    door=APP_DOOR,
  )
  return JSONResponse({"data": {"question_id": answered["question"]["question_id"], "fact_id": answered["fact_id"], "fact": answered["fact"]}})


@router.post("/questions/{id}/close", summary="Close a question without an answer", response_model=None)
@with_route_context("questions.close", require_write=True)
async def close_company_question(request: Request, ctx: RouteContext, id: str) -> Response:
  try:
    body = await validate_body(request, CloseBody, log=ctx.log, operation="questions.close")
  except ValidationFailed as failed:
    return failed.response
  closed = await close_as_person(ctx.session, company_id=ctx.company_id, question_id=id, reason=body.reason, user_id=ctx.user.id, door=APP_DOOR)
  return JSONResponse({"data": {"question_id": closed["question_id"], "close_reason": closed["close_reason"]}})


@router.post("/questions/{id}/reopen", summary="Undo an answer or a close", response_model=None)
@with_route_context("questions.reopen", require_write=True)
async def reopen_company_question(ctx: RouteContext, id: str) -> Response:
  reopened = await reopen_question(ctx.session, company_id=ctx.company_id, question_id=id, user_id=ctx.user.id)
  return JSONResponse({"data": {"question_id": reopened["question_id"]}})
