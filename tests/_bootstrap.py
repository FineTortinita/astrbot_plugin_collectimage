"""Allow unittest discovery in named worktrees, with or without AstrBot."""

import importlib.util
import logging
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace


def _module(name):
    module = ModuleType(name)
    sys.modules[name] = module
    parent, _, child = name.rpartition('.')
    if parent:
        setattr(sys.modules[parent], child, module)
    return module


# The checkout folder may be a generated worktree ID. Always test its own sources.
package = 'astrbot_plugin_collectimage'
if package not in sys.modules:
    _module(package).__path__ = [str(Path(__file__).resolve().parents[1])]


if 'astrbot' not in sys.modules and importlib.util.find_spec('astrbot') is None:
    class Star:
        def __init__(self, context):
            self.context = context

    class Image:
        def __init__(self, file='', url=''):
            self.file, self.url = file, url

        @classmethod
        def fromFileSystem(cls, path):
            return cls(file=path)

        async def convert_to_file_path(self):
            return self.file

    class Plain:
        def __init__(self, text):
            self.text = text

    class Reply:
        def __init__(self, id='', chain=None, message_str=''):
            self.id, self.chain, self.message_str = id, chain, message_str

    def decorator(*args, **kwargs):
        return lambda target: target

    _module('astrbot')
    api = _module('astrbot.api')
    api.logger = logging.getLogger('collectimage.tests')
    api.AstrBotConfig = dict
    event = _module('astrbot.api.event')
    event.AstrMessageEvent = event.MessageEventResult = object
    filters = _module('astrbot.api.event.filter')
    filters.EventMessageType = SimpleNamespace(GROUP_MESSAGE='group')
    filters.command = filters.event_message_type = filters.llm_tool = decorator
    star = _module('astrbot.api.star')
    star.Context = object
    star.Star = Star
    star.StarTools = SimpleNamespace(get_data_dir=lambda name: name)
    star.register = decorator
    _module('astrbot.core')
    _module('astrbot.core.message')
    components = _module('astrbot.core.message.components')
    components.Image, components.Plain, components.Reply = Image, Plain, Reply
    components.Forward = type('Forward', (), {})
    _module('astrbot.core.star')
    _module('astrbot.core.star.filter')
    _module('astrbot.core.star.filter.command').GreedyStr = str
