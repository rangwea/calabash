"""Friendly tool API errors and value-free diagnostics in the current run log."""

import json
import logging
import re
import traceback
from pathlib import Path
from typing import get_args
from uuid import uuid4

from fastapi.exceptions import RequestValidationError, ResponseValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.exceptions import HTTPException

from core.i18n import t

# Only host-owned labels and templates reach the page. Never forward detail or input values.
_FIELDS = {
    'amount': '金额', 'total': '总额', 'quantity': '数量', 'price': '单价',
    'customer': '客户', 'name': '名称', 'date': '日期', 'id': '编号',
}
_REASONS = {
    'required': '{field}不能为空，请补全后重试',
    'number': '{field}不是有效数字，请检查后重试',
    'date': '{field}不是有效日期，请检查后重试',
    'duplicate': '{field}重复，请检查后重试',
    'range': '{field}超出允许范围，请检查后重试',
    'missing_column': '缺少{field}列，请检查表头后重试',
}


def validation_message(detail):
    if type(detail) is str:
        # Recognize the exact amount checks emitted by existing spreadsheet tools.
        match = re.fullmatch(r'第 ([1-9][0-9]{0,6}) 行金额(为空，请补全|不是有效数字，请检查)后重试', detail)
        if not match:
            return None
        detail = {'row': int(match[1]), 'field': 'amount', 'reason': 'required' if match[2].startswith('为空') else 'number'}
    if type(detail) is not dict or len(detail) > 3 or detail.keys() - {'field', 'reason', 'row'}:
        return None
    field, reason, row = detail.get('field'), detail.get('reason'), detail.get('row')
    if type(field) is not str or type(reason) is not str or reason not in _REASONS:
        return None
    label = _FIELDS.get(field, field)
    if label not in _FIELDS.values():
        return None
    message = t(_REASONS[reason], field=t(label))
    if 'row' not in detail:
        return message
    if type(row) is int and 1 <= row <= 9_999_999:
        return t('第 {row} 行，{message}', row=row, message=message)
    return None


def field_names(route):
    """Only schema-declared names can appear in validation diagnostics."""
    names = {'body', 'query', 'path', 'response'}
    dependent = getattr(route, 'dependant', None)
    pending = [getattr(route, 'response_model', None)]
    for kind in ('body_params', 'query_params', 'path_params'):
        for field in getattr(dependent, kind, ()):
            names.add(field.name)
            pending.append(field.field_info.annotation)
    seen = set()
    while pending and len(seen) < 100:
        model = pending.pop()
        if id(model) in seen:
            continue
        seen.add(id(model))
        pending.extend(get_args(model))
        if isinstance(model, type) and issubclass(model, BaseModel):
            for name, field in model.model_fields.items():
                names.add(name)
                pending.append(field.annotation)
    return names


def failure(request, error, root, diagnostics=None):
    route = request.scope.get('route')
    request_id = getattr(request.state, 'api_request_id', None) or uuid4().hex
    status = 500
    code = 'operation_failed'
    message = t('工具暂时未能完成操作，请重试或让 AI 帮你修复')
    details = []
    allowed_fields = field_names(route)
    if isinstance(error, (RequestValidationError, ResponseValidationError)):
        is_input = isinstance(error, RequestValidationError)
        status = 422 if is_input else 500
        code = 'request_validation_failed' if is_input else 'response_validation_failed'
        if is_input:
            message = t('请检查填写的内容或所选文件后重试')
        for item in error.errors()[:20]:
            # Pydantic errors also contain input values and validator context.
            # Keep only field locations and machine-readable error kinds.
            location = [part if type(part) is int or isinstance(part, str) and part in allowed_fields else '<field>'
                        for part in item.get('loc', ())]
            details.append({'location': location[:8], 'kind': str(item.get('type', 'invalid'))[:80]})
    elif isinstance(error, HTTPException):
        status = error.status_code
        code = {404: 'not_found', 409: 'conflict'}.get(status, 'invalid_request' if status < 500 else 'operation_failed')
        if status < 500:
            message = t('请检查填写的内容或所选文件后重试')
        if status in (400, 422) and not request.url.path.startswith('/api/sdk/'):
            safe = validation_message(error.detail)
            if safe:
                # Expected business input errors do not indicate a broken preview.
                request.state.validation_detail = error.detail
                return JSONResponse({'error': {'code': 'invalid_input', 'message': safe, 'request_id': request_id}},
                                    status_code=status, headers={'X-Calabash-Request-Id': request_id})
    frames = []
    for frame in traceback.extract_tb(error.__traceback__):
        try:
            path = Path(frame.filename).resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            continue
        if path.startswith('backend/'):
            frames.append({'file': path, 'line': frame.lineno, 'function': frame.name})
    record = {'request_id': request_id, 'method': request.method,
              'route': getattr(route, 'path', '<unmatched>'),
              'operation': getattr(route, 'operation_id', None), 'code': code,
              'exception': type(error).__name__, 'fields': details, 'frames': frames[-12:]}
    logging.getLogger(__name__).error('Tool API diagnostic %s', json.dumps(record, ensure_ascii=False))
    if diagnostics:
        diagnostic = {'code': 'API_INPUT' if code == 'request_validation_failed' else 'API_RESPONSE' if code == 'response_validation_failed' else 'API_FAILURE',
                      'operation': record['operation'], 'exception': record['exception'], 'status': status, 'fields': details}
        if frames:
            diagnostic.update({key: frames[-1][key] for key in ('file', 'line')})
        diagnostics.event(diagnostic)
    return JSONResponse({'error': {'code': code, 'message': message, 'request_id': request_id}},
                        status_code=status, headers={'X-Calabash-Request-Id': request_id})


def install(app, root, diagnostics=None):
    async def handle(request, error):
        return failure(request, error, root, diagnostics)
    for kind in (RequestValidationError, ResponseValidationError, HTTPException):
        app.add_exception_handler(kind, handle)
