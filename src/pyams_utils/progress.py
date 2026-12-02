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

"""PyAMS_utils.progress module

This module can be used to get progress status on a long-running operation.

The process is as follows:

 - the server generate a unique "progress ID", which is sent to the client browser into a POST response
 - the view calls "init_progress_status(progress_id, request.principal.id, "Task label") when
   starting its long operation
 - during the operation, a call is made regularly to "set_progress_status(progress_id)"; additional
   arguments can contain a status (to indicate if operation is finished or not), and a simple
   "message" or two "length" and "current" arguments which can specify the length of the operation
   and its current position
 - at the end of the operation, the view calls "set_progress_status(progress_id, 'finished')" to
   specify that the operation is finished.

During the whole operation, while waiting for server response, the client browser can send
requests to "get_progress_status.json", providing the progress ID, to get the operation progress.
This last operation is done automatically in PyAMS forms.
"""

from datetime import datetime, timezone
from threading import local
from uuid import uuid4

from beaker import cache
from pyramid.httpexceptions import HTTPBadRequest
from pyramid.view import view_config

from pyams_utils.dict import camel_dict
from pyams_utils.interfaces.progress import FINISHED_PROGRESS_STATUS, RUNNING_PROGRESS_STATUS, SUCCESS_END_STATUS, \
    UNKNOWN_END_STATUS, \
    UNKNOWN_PROGRESS_STATUS
from pyams_utils.lock import locked

__docformat__ = 'restructuredtext'


_LOCAL = local()


PROGRESS_CACHE_NAME = 'PyAMS::progress'
PROGRESS_TASKS_CACHE_KEY = 'running_tasks'
PROGRESS_LOCK_NAME = 'tasks_progress_lock'
PROGRESS_TASK_KEY = 'task::{0}'


def get_tasks_cache():
    """Get cache storing tasks list"""
    try:
        tasks_cache = _LOCAL.running_tasks_cache
    except AttributeError:
        manager = cache.CacheManager(**cache.cache_regions['persistent'])
        tasks_cache = _LOCAL.running_tasks_cache = manager.get_cache(PROGRESS_CACHE_NAME)
    return tasks_cache


def get_progress_cache():
    """Get cache storing tasks progress"""
    try:
        local_cache = _LOCAL.progress_cache
    except AttributeError:
        manager = cache.CacheManager(**cache.cache_regions['default'])
        local_cache = _LOCAL.progress_cache = manager.get_cache(PROGRESS_CACHE_NAME)
    return local_cache


def get_running_tasks():
    """Get list of running tasks"""
    tasks_cache = get_tasks_cache()
    return tasks_cache.get_value(PROGRESS_TASKS_CACHE_KEY, createfunc=set)


def set_running_tasks(tasks):
    """Update list of running tasks"""
    tasks_cache = get_tasks_cache()
    tasks_cache.set_value(PROGRESS_TASKS_CACHE_KEY, tasks)


def get_progress_id():
    """Get a new progress ID for a new task"""
    return str(uuid4())


@locked(name=PROGRESS_LOCK_NAME)
def init_progress_status(progress_id,
                         owner,
                         label,
                         tags=None,
                         length=None,
                         current=None):
    # pylint: disable=too-many-arguments
    """Initialize progress status for given task

    :param str progress_id: task ID
    :param str owner: user ID associated with this task
    :param str label: label associated with this task
    :param tags: list of tags associated with given task
    :param int length: whole length of the given task, if available
    :param int current: current position in the whole task length, if available
    """
    status = {
        'status': RUNNING_PROGRESS_STATUS,
        'end_status': UNKNOWN_END_STATUS,
        'owner': owner,
        'label': label,
        'tags': tags,
        'length': length,
        'current': current,
        'started': datetime.now(timezone.utc).isoformat()
    }
    # Store task status
    cache_key = PROGRESS_TASK_KEY.format(progress_id)
    progress_cache = get_progress_cache()
    progress_cache.set_value(cache_key, camel_dict(status))
    # Store task in running tasks list
    tasks = get_running_tasks()
    tasks.add(progress_id)
    set_running_tasks(tasks)


@locked(name=PROGRESS_LOCK_NAME)
def set_progress_status(progress_id,
                        status=RUNNING_PROGRESS_STATUS,
                        message=None,
                        length=None,
                        current=None,
                        events=None,
                        action=None,
                        action_label=None,
                        end_status=UNKNOWN_END_STATUS):
    """Set status of given task

    :param str progress_id: task ID
    :param str status: new status of the given task
    :param str message: status message associated with the given task
    :param int length: whole length of the given task, if available
    :param int current: current position in the whole task length, if available
    :param str end_status: end status of the given task (error, success or unknown)
    """
    progress_cache = get_progress_cache()
    cache_key = PROGRESS_TASK_KEY.format(progress_id)
    try:
        task_status = progress_cache.get_value(cache_key)
    except KeyError:
        task_status = {'status': UNKNOWN_PROGRESS_STATUS}
    if (status == FINISHED_PROGRESS_STATUS) and not end_status:
        end_status = SUCCESS_END_STATUS
    task_status.update({
        'status': status,
        'end_status': end_status,
        'message': message,
        'length': length,
        'current': current
    })
    if events:
        task_status['@myams.events'] = events
    if action:
        task_status.update({
            'action': action,
            'action_label': action_label
        })
    progress_cache.set_value(cache_key, camel_dict(task_status))


@locked(name=PROGRESS_LOCK_NAME)
def get_progress_status(progress_id):
    """Get status of given task"""
    progress_cache = get_progress_cache()
    cache_key = PROGRESS_TASK_KEY.format(progress_id)
    try:
        status = progress_cache.get_value(cache_key)
    except KeyError:
        status = {'status': UNKNOWN_PROGRESS_STATUS}
    else:
        if status.get('status') == FINISHED_PROGRESS_STATUS:
            progress_cache.remove_value(cache_key)
            tasks = get_running_tasks()
            if progress_id in tasks:
                tasks.remove(progress_id)
    return status


@view_config(name='get-progress-status.json', renderer='json')
def get_progress_status_view(request):
    """Get progress status of a given task

    Each submitted task is identified by an ID defined when the task is created
    """
    progress_id = request.get_param('progress_id')
    if progress_id is None:
        raise HTTPBadRequest("Missing argument")
    return camel_dict(get_progress_status(progress_id))
