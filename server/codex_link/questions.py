"""Project native question requests and validate replies to the original request."""
import json
import re

from .security import ApiError, digest

USER_INPUT = 'item/tool/requestUserInput'
ASYNC_INPUT = 'codex/asyncQuestion'
ASYNC_TOOL = 'request_user_input_async'
REPLY_OPEN = '<send_user_message_question_reply>'
REPLY_CLOSE = '</send_user_message_question_reply>'
CALL_ID = re.compile(r'call_[a-zA-Z0-9_-]{1,150}')
OPTION_PICKER = 'item/tool/requestOptionPicker'
TOOL_CALL = 'item/tool/call'
ELICITATION = 'mcpServer/elicitation/request'
MAX_QUESTIONS = 16
MAX_QUESTION_BYTES = 30000


def pending_requests(thread, state):
    for request in state.get('requests') or []:
        if not isinstance(request, dict) or request.get('completed') is True:
            continue
        params = request.get('params') or {}
        if isinstance(params, dict) and params.get('threadId') in (None, '', thread):
            if 'id' in request or 'token' in request:
                yield request


def async_replies(item):
    if item.get('type') not in ('userMessage', 'steeringUserMessage'):
        return []
    content = item.get('content') or item.get('input')
    if isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict):
        part = content[0]
        content = part.get('text') if part.get('type') in ('text', 'input_text') else None
    if isinstance(content, dict):
        content = content.get('text')
    if not isinstance(content, str) or len(content) > 200000:
        return []
    text = content.strip()
    if not text.startswith(REPLY_OPEN) or not text.endswith(REPLY_CLOSE):
        return []
    try:
        values = json.loads(text[len(REPLY_OPEN):-len(REPLY_CLOSE)])
        values = [values] if isinstance(values, dict) else values
        if not isinstance(values, list) or not 0 < len(values) <= MAX_QUESTIONS:
            return []
        for value in values:
            if not isinstance(value, dict) or not isinstance(value.get('question'), str) or not isinstance(value.get('answer'), str):
                return []
            identity = value.get('questionItemId')
            if not isinstance(identity, str) or len(identity) > 220:
                return []
            key = json.loads(identity)
            if (not isinstance(key, list) or len(key) != 3 or key[0] != ASYNC_TOOL
                    or not isinstance(key[1], str) or not CALL_ID.fullmatch(key[1])
                    or type(key[2]) is not int or not 0 <= key[2] < MAX_QUESTIONS):
                return []
        return values
    except (ValueError, RecursionError):
        return []


def async_question_requests(thread, turns):
    if not turns:
        return
    turn = turns[-1]
    turn_id = turn.get('turnId') or turn.get('id')
    if not turn_id or turn.get('status') not in ('inProgress', 'completed'):
        return
    # Only the latest turn can offer an async question for a reply.
    answered = set()
    for item in reversed(turn.get('items') or []):
        if not isinstance(item, dict):
            continue
        kind = item.get('type')
        if kind == 'userMessage' or (kind == 'steeringUserMessage' and
                (item.get('status') == 'accepted' or item.get('steerAcknowledged') is True)):
            answered.update(tuple(json.loads(reply['questionItemId'])) for reply in async_replies(item))
        if kind != 'agentMessage':
            continue
        identity, questions = item.get('id'), item.get('questions')
        if (not isinstance(identity, str) or not CALL_ID.fullmatch(identity)
                or not isinstance(questions, list) or not 0 < len(questions) <= MAX_QUESTIONS):
            continue
        open_questions = []
        for index, question in enumerate(questions):
            key = (ASYNC_TOOL, identity, index)
            if key in answered or not isinstance(question, dict):
                continue
            title, options = question.get('title'), question.get('options') or []
            if (not isinstance(title, str) or not title.strip() or not isinstance(options, list)
                    or any(not isinstance(label, str) for label in options)):
                continue
            open_questions.append({'id': json.dumps(key, separators=(',', ':')), 'question': title,
                'options': [{'label': label} for label in options], 'isOther': True})
        if open_questions:
            yield {'id': identity, 'method': ASYNC_INPUT,
                   'params': {'threadId': thread, 'turnId': turn_id, 'questions': open_questions}}


def async_question_key(request):
    params = request['params']
    return digest(json.dumps([params['threadId'], params['turnId'], request['id']], separators=(',', ':')))


def async_answer_message(request, answers):
    form = question_form(request)
    validated = user_input_response(form, answers)['answers']
    replies = []
    for question in form['questions']:
        values = validated[question['id']]['answers']
        if len(values) != 1:
            raise ApiError('bad_answers', '每个异步提问只接受一个回答')
        replies.append({'questionItemId': question['id'], 'question': question['question'], 'answer': values[0]})
    text = json.dumps(replies, ensure_ascii=False, separators=(',', ':'))
    if len(text) > 190000:
        raise ApiError('bad_answers', '回答内容过长，请缩短后重试')
    return f'{REPLY_OPEN} {text} {REPLY_CLOSE}'


def waiting_status(state):
    runtime = state.get('threadRuntimeStatus') or state.get('runtime') or {}
    flags = (runtime.get('activeFlags') or []) if isinstance(runtime, dict) else []
    if 'waitingOnUserInput' in flags:
        return 'question'
    if 'waitingOnApproval' in flags:
        return 'approval'
    if any(isinstance(value, dict) and value.get('completedAtMs') is None
           for value in state.get('externalRequests') or []):
        return 'desktop'
    return None


def pending_indicator(thread, state):
    native = waiting_status(state)
    if native:
        return native
    fallback = None
    for request in pending_requests(thread, state):
        method = request.get('method')
        params = request.get('params') or {}
        if (method in (USER_INPUT, OPTION_PICKER)
                or method == TOOL_CALL and params.get('tool') in ('request_onboarding_input', 'request_option_picker')
                or method == ELICITATION and params.get('mode') in ('form', 'openai/form')):
            return 'question'
        fallback = 'approval'
    return fallback


def pending_input_item(turns):
    if not turns or turns[-1].get('status') != 'inProgress':
        return None
    return next((item for item in reversed(turns[-1].get('items') or [])
                 if isinstance(item, dict) and item.get('type') == 'userInputResponse'
                 and item.get('completed') is False), None)


def question_form(request):
    """Return public question fields and the only supported answer transport."""
    method = request.get('method')
    params = request.get('params') or request
    questions = None
    transport = None
    message = params.get('message') or params.get('reason') or ''
    if method in (USER_INPUT, ASYNC_INPUT):
        questions = params.get('questions')
        transport = 'async-message' if method == ASYNC_INPUT else 'user-input'
    elif method == TOOL_CALL and params.get('tool') in ('request_onboarding_input', 'request_option_picker'):
        arguments = params.get('arguments')
        if isinstance(arguments, dict):
            if params['tool'] == 'request_onboarding_input':
                questions, transport = arguments.get('questions'), 'user-input'
            else:
                questions = [dict(arguments, id='choice')]
    elif method == OPTION_PICKER:
        questions = [dict(params, id='choice')]
    elif method == ELICITATION:
        # OAuth, permission approvals and arbitrary MCP UI stay with the native App.
        # Its credentials, URLs and metadata do not belong in a generic answer form.
        if params.get('mode') in ('form', 'openai/form'):
            return {'questions': [], 'canAnswer': False,
                    'message': message if isinstance(message, str) else ''}
        return None
    else:
        return None

    clean = []
    if isinstance(questions, list) and 0 < len(questions) <= MAX_QUESTIONS:
        for question in questions:
            if not isinstance(question, dict):
                break
            identity, prompt = question.get('id'), question.get('question')
            if (not isinstance(identity, str) or not 0 < len(identity) <= 160
                    or not isinstance(prompt, str) or not prompt.strip()
                    or len(prompt) > MAX_QUESTION_BYTES
                    or any(q['id'] == identity for q in clean)):
                break
            options = question.get('options') or []
            if not isinstance(options, list) or len(options) > 64:
                break
            labels = []
            for option in options:
                if not isinstance(option, dict) or not isinstance(option.get('label'), str) or not option['label'].strip():
                    break
                labels.append({'label': option['label'], 'description': option.get('description')
                               if isinstance(option.get('description'), str) else ''})
            if len(labels) != len(options):
                break
            value = {'id': identity, 'question': prompt,
                     'header': question.get('header') if isinstance(question.get('header'), str) else '',
                     'options': labels, 'isSecret': question.get('isSecret') is True,
                     'isOther': question.get('isOther') is True}
            if len(json.dumps(value, ensure_ascii=False).encode()) > MAX_QUESTION_BYTES:
                break
            clean.append(value)
    complete = isinstance(questions, list) and len(clean) == len(questions) and bool(clean)
    if not complete:
        clean = []
        if isinstance(questions, list) and questions and isinstance(questions[0], dict):
            message = str(questions[0].get('question') or message)[:500]
    return {'questions': clean, 'canAnswer': bool(complete and transport),
            'canSkip': complete and method in (USER_INPUT, ASYNC_INPUT),
            'message': message[:500] if isinstance(message, str) else ''}


def user_input_response(form, answers):
    if not form or not form['canAnswer']:
        raise ApiError('desktop_required', '请在电脑端原生 App 回答这个问题', 409)
    if not isinstance(answers, dict) or set(answers) != {q['id'] for q in form['questions']}:
        raise ApiError('bad_answers', '请完整回答当前问题')
    for question in form['questions']:
        values = answers[question['id']]
        labels = {option['label'] for option in question['options']}
        if (not isinstance(values, list) or not 1 <= len(values) <= 10
                or any(not isinstance(value, str) or not value.strip() or len(value) > 20000 for value in values)
                or labels and not question['isOther'] and any(value not in labels for value in values)):
            raise ApiError('bad_answers', '请按当前问题提供有效回答')
    return {'answers': {key: {'answers': values} for key, values in answers.items()}}
