#
# Copyright (c) 2008-2015 Thierry Florac <tflorac AT ulthar.net>
# All Rights Reserved.
#
# This software is subject to the provisions of the Zope Public License,
# Version 2.1 (ZPL).  A copy of the ZPL should accompany this distribution.
# THIS SOFTWARE IS PROVIDED "AS IS" AND ANY AND ALL EXPRESS OR IMPLIED
# WARRANTIES ARE DISCLAIMED, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED
# WARRANTIES OF TITLE, MERCHANTABILITY, AGAINST INFRINGEMENT, AND FITNESS
# FOR A PARTICULAR PURPOSE.
#

"""PyAMS_utils.request module


"""
import datetime
import inspect
import json
import logging
from datetime import timezone

from pyramid.httpexceptions import HTTPBadRequest, HTTPException
from pyramid.interfaces import IRequest, IRequestFactory
from pyramid.path import DottedNameResolver
from pyramid.request import Request
from pyramid.settings import asbool
from pyramid.threadlocal import get_current_registry, get_current_request
from zope.annotation.interfaces import IAnnotations, IAttributeAnnotatable
from zope.interface import Interface, alsoProvides

from pyams_utils.adapter import ContextRequestViewAdapter, adapter_config
from pyams_utils.interfaces import DISPLAY_CONTEXT_KEY_NAME, ICacheKeyValue, MissingRequestError
from pyams_utils.interfaces.tales import ITALESExtension

__docformat__ = 'restructuredtext'
__resolver__ = DottedNameResolver(__name__)


LOGGER = logging.getLogger('PyAMS (utils)')

_MARKER = object()


class RequestSelector:
    """Interface based request selector

    This selector can be used as a subscriber predicate to define
    an interface that the event's 'request' attribute must support for the event to be applied:

    .. code-block:: python

        from pyams_utils.interfaces.site import ISiteRoot

        @subscriber(IBeforeTraverseEvent, request_selector=IPyAMSLayer)
        def before_traverse_event(event):
            '''This is an event handler for an IPyAMSRequest modification event'''
    """

    def __init__(self, ifaces, config):  # pylint: disable=unused-argument
        if not isinstance(ifaces, (list, tuple, set)):
            ifaces = (ifaces,)
        self.interfaces = ifaces

    def text(self):
        """Predicate label"""
        return 'request_selector = %s' % str(self.interfaces)

    phash = text

    def __call__(self, event):
        for intf in self.interfaces:
            try:
                if intf.providedBy(event.request):
                    return True
            except (AttributeError, TypeError):
                if isinstance(event.request, intf):
                    return True
        return False


def get_cache_key(prefix, func, obj, request, *args, **kwargs) -> str:
    """Request cache key getter"""
    key = prefix or func.__name__
    if obj is not request:
        key += f'::{ICacheKeyValue(obj)}'
    key_args = tuple(filter(lambda x: x is not request, args))
    if key_args:
        key += '::' + '::'.join((ICacheKeyValue(arg) for arg in key_args))
    if kwargs:
        key += '::' + \
               '::'.join((f'{key}={ICacheKeyValue(val)}'
                          for key, val in kwargs.items()))
    return key


def request_property(key=None, prefix=None, log=False):
    """Define a method decorator used to store result into current request's annotations

    If no request is currently running, a new one is created.
    `key` is a required argument; if None, the key will be the method's object

    :param str|func key: annotations value key; if *None*, the key will be the method's object; if
        *key* is a callable object, it will be called to get the actual session key
    :param str prefix: prefix to use for session key; if *None*, the prefix will be the property
        name
    :param bool log: if True, request cache activity is logged
    """

    def request_decorator(func):

        def wrapper(obj, key, *args, **kwargs):
            request = query_request()
            if request is not None:
                if callable(key):
                    key = key(obj, request, *args, **kwargs)
                if not key:
                    key = get_cache_key(prefix, func, obj, request, *args, **kwargs)
                if log:
                    LOGGER.debug(f">>> Looking for request cache key {key}")
                data = get_request_data(request, key, _MARKER)
                if data is _MARKER:
                    if log:
                        LOGGER.debug(f"  < no cached value!")
                    data = func
                    if callable(data):
                        data = data(obj, *args, **kwargs)
                    set_request_data(request, key, data)
                    if log:
                        LOGGER.debug(f"<<< storing value to cache: {data!r}")
                else:
                    if log:
                        LOGGER.debug(f"  < cached value found!")
                        LOGGER.debug(f"<<< {data!r}")
            else:
                data = func
                if callable(data):
                    data = data(obj, *args, **kwargs)
            return data

        return lambda x, *args, **kwargs: wrapper(x, key, *args, **kwargs)

    return request_decorator


class PyAMSRequest(Request):
    """Custom request factory

    Used to add 'context' argument to 'effective_principals' method call
    to be able to get 'roles' principals
    """

    @request_property(key=None)
    def has_permission(self, permission, context=None):
        return super().has_permission(permission, context)


INTERNAL_USER_ID = 'system:internal'


class PyAMSInternalRequest(PyAMSRequest):
    """PyAMS internal request"""

    principal_id = INTERNAL_USER_ID


def get_request(raise_exception=True):
    """Get current request

    Raises a NoInteraction exception if there is no active request.
    """
    request = get_current_request()
    if (request is None) and raise_exception:
        raise MissingRequestError("No request")
    return request


def query_request():
    """Query current request

    Returns None if there is no active request"""
    try:
        return get_request()
    except MissingRequestError:
        return None


def create_request(path='/', environ=None, base_url=None, headers=None,
                   POST=None, registry=None, principal_id=None, **kwargs):
    """Create a new request"""
    if registry is None:
        registry = get_current_registry()
    if principal_id == INTERNAL_USER_ID:
        factory = PyAMSInternalRequest
    else:
        factory = registry.queryUtility(IRequestFactory)
        if factory is None:
            factory = PyAMSRequest
    root = kwargs.pop('root', None)
    context = kwargs.pop('context', None)
    display_context = kwargs.pop('display_context', None)
    view_name = kwargs.pop('view_name', '')
    request = factory.blank(path, environ, base_url, headers, POST, **kwargs)
    request.registry = registry  # pylint: disable=attribute-defined-outside-init
    request.root = root
    request.context = context
    request.display_context = context if display_context is None else display_context
    request.view_name = view_name
    request.annotations = get_annotations(request)
    request.get_param = lambda *args, **kwargs: get_param(request, *args, **kwargs)
    if principal_id is not None:
        try:
            # pylint: disable=import-outside-toplevel
            from pyams_security.utility import get_principal
        except ImportError:
            pass
        else:
            request.principal = get_principal(request, principal_id)
    return request


# pylint: disable=invalid-name,too-many-arguments,attribute-defined-outside-init
def check_request(path='/', environ=None, base_url=None, headers=None,
                  POST=None, registry=None, principal_id=None, **kwargs):
    """Get current request, or create a new blank one if missing"""
    try:
        return get_request()
    except MissingRequestError:
        return create_request(path, environ, base_url, headers, POST, registry, principal_id,
                              **kwargs)


def copy_request(request):
    """Create clone of given request, keeping registry and root as well"""
    root = getattr(request, 'root', None)
    request = request.copy()
    if not hasattr(request, 'registry'):
        registry = get_current_registry()
        request.registry = registry
    request.root = root
    request.annotations = get_annotations(request)
    return request


def get_annotations(request):
    """Define 'annotations' request property

    This function is automatically defined as a custom request method on package include.
    """
    alsoProvides(request, IAttributeAnnotatable)
    return IAnnotations(request, None)


def _get_param_from_dict(request, params, name, default=_MARKER, type=None,
                         validate=None, loads=True, nullable=False):
    """
    Pull a parameter out of a dict and perform type conversion.

    Parameters
    ----------
    request : :class:`~pyramid.request.Request`
    params : dict
    name : str
        The name of the parameter to retrieve
    default : object
        The default value to use if the parameter is missing
    type : type
        A python type such as str, list, dict, bool, or datetime
    validate : callable, optional
        Callable test to validate parameter value
    loads : bool
        If True, JSON decode list/dict data types

    Raises
    ------
    exc : :class:`~pyramid.httpexceptions.HTTPBadRequest`
        If the parameter is missing and no default specified

    """
    type = __resolver__.maybe_resolve(type)
    # If the type arg is wrapped with @argify, then it is a multi-param
    # argument and retrieves its parameters directly
    if type is not None:
        if getattr(type, '__argify__', False):
            return type(request.context, request)
        elif hasattr(type, '__from_json__'):
            if getattr(type.__from_json__, '__argify__', False):
                return type.__from_json__(request.context, request)

    try:
        if hasattr(params, 'getall'):
            arg = params.getall(name)
            if not arg:
                raise KeyError
            if len(arg) == 1:
                arg = arg[0]
        else:
            arg = params[name]
    except KeyError:
        if default is _MARKER:
            if nullable:
                return None
            raise HTTPBadRequest("Missing argument '%s'" % name)
        else:
            return default
    try:
        if (arg is None) and nullable:
            return None
        if type is None:
            value = arg
        elif type is list or type is dict:
            if loads and isinstance(arg, str):
                arg = json.loads(arg)
            if not isinstance(arg, type):
                raise HTTPBadRequest("Argument '%s' is the wrong type!" % name)
            value = arg
        elif type is set:
            if loads:
                arg = json.loads(arg)
            value = set(arg)
        elif type is datetime.datetime or type is datetime:
            value = datetime.datetime.fromtimestamp(float(arg), timezone.utc)
        elif type is datetime.timedelta:
            value = datetime.timedelta(seconds=float(arg))
        elif type is datetime.date:
            if isinstance(arg, float) or arg.isdigit():
                value = datetime.datetime.fromtimestamp(int(arg), timezone.utc).date()
            else:
                value = datetime.datetime.strptime(arg, '%Y-%m-%d').date()
        elif type is bool:
            value = asbool(arg)
        elif type is float:
            value = type(arg)
        else:
            if loads:
                arg = json.loads(arg)
            if hasattr(type, '__from_json__'):
                argspec = inspect.getfullargspec(type.__from_json__)
                args = list(argspec.args)
                # Pop the leading 'cls' if this is a classmethod
                if inspect.ismethod(type.__from_json__):
                    args.pop(0)
                if len(args) == 1 and argspec.varargs is None:
                    value = type.__from_json__(arg)
                else:
                    value = type.__from_json__(request, arg)
            else:
                value = type(arg)
        if (validate is not None) and not validate(value):
            raise HTTPBadRequest("Validation check on '%s' failed" % name)
        return value
    except Exception as e:
        if isinstance(e, HTTPException):
            raise
        raise HTTPBadRequest("Badly formatted parameter '%s'" % name)


def _get_param_from_request(request, name):
    """
    Pull the relevant parameters off the request.

    Parameters
    ----------
    request : :class:`~pyramid.interfaces.IRequest`

    Returns
    -------
    params : dict
    loads : bool
        If true, any lists/dicts in the params need to be decoded from JSON

    """
    if request.method not in ('GET', 'DELETE'):
        content_type = getattr(request, 'content_type', '').split(';', 1)[0]
        if content_type == 'application/json':
            return request.json_body, False
    return request.params, True
    

def get_param(request, name, default=None, type=None, validate=None, nullable=False):
    """Extract param from request

    This request method is used to extract a parameter from a request.
    Parameter can be provided via request URL, POST data or GET data, in JSON
    or in classic params when using x-www-form-urlencoded content type.
    """
    params, loads = _get_param_from_request(request, name)
    return _get_param_from_dict(request, params, name, default=default, loads=loads,
                                type=type, validate=validate, nullable=nullable)


def get_debug(request):  # pylint: disable=unused-argument
    """Define 'debug' request property

    This function is automatically defined as a custom request method on package include.
    """
    class Debug():
        """Request debug class"""
        def __init__(self):
            self.showTAL = False
            self.sourceAnnotations = False
    return Debug()


def get_request_data(request, key, default=None):
    """Get data associated with request

    :param request: the request containing requested data
    :param str key: request data annotation key
    :param object default: the default value when data is missing
    :return: the requested value, or *default*
    """
    try:
        annotations = request.annotations
    except (TypeError, AttributeError):
        annotations = get_annotations(request)
    return annotations.get(key, default)


def set_request_data(request, key, value):
    """Associate data with request

    :param request: the request in which to set data
    :param str key: request data annotation key
    :param object value: the value to be set in request annotation
    """
    try:
        annotations = request.annotations
    except (TypeError, AttributeError):
        annotations = get_annotations(request)
    annotations[key] = value


def get_display_context(request):
    """Get current display context

    The display context can be used when we generate a page to display an object in the context
    of another one; PyAMS_content package is using this feature to display "shared" contents as
    is they were located inside another site or folder...
    """
    return get_request_data(request, DISPLAY_CONTEXT_KEY_NAME, request.context)


@adapter_config(name='request_data',
                required=(Interface, IRequest, Interface),
                provides=ITALESExtension)
class RequestDataExtension(ContextRequestViewAdapter):
    """extension:request_data TALES extension for Pyramid request

    This TALES extension can be used to get a request data, previously stored in the request via
    an annotation.

    For example:

    .. code-block:: xml

        <div tal:content="extension:request_data('my.annotation.key')">...</div>
    """

    def render(self, key, default=None):
        """See :py:class:`ITALESExtension <pyams_utils.interfaces.tales.ITALESExtension>`
        interface
        """
        return get_request_data(self.request, key, default)
