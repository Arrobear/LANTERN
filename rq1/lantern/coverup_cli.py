#!/usr/bin/env python3
import os

# CoverUp imports LiteLLM internally. Patch only the compatibility points needed
# by the OpenAI-compatible endpoint before importing CoverUp itself.
import litellm

MODEL = os.environ['COVERUP_FC_MODEL']
original_supports = litellm.supports_function_calling
original_acreate = litellm.acreate


def supports_function_calling(model, *args, **kwargs):
    if model == MODEL:
        return True
    return original_supports(model, *args, **kwargs)


async def acreate(*args, **kwargs):
    if kwargs.get('model') == MODEL and 'deepseek' in MODEL.lower():
        extra_body = dict(kwargs.get('extra_body') or {})
        extra_body.setdefault('thinking', {'type': 'disabled'})
        kwargs['extra_body'] = extra_body
    return await original_acreate(*args, **kwargs)


litellm.supports_function_calling = supports_function_calling
litellm.acreate = acreate
litellm.completion_cost = lambda *args, **kwargs: 0

from coverup.coverup import main


if __name__ == '__main__':
    raise SystemExit(main())
