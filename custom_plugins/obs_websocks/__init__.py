'''OBS Actions'''
import logging
logger = logging.getLogger(__name__)
from eventmanager import Evt
from EventActions import ActionEffect
from RHUI import UIField, UIFieldType, UIFieldSelectOption
import simpleobsws
import asyncio
import asyncio_gevent
import gevent.lock

TIMEOUT = 5  # seconds to wait for OBS before giving up on a connect or request

asyncio.set_event_loop_policy(asyncio_gevent.EventLoopPolicy())
loop = asyncio.get_event_loop()
# only one greenlet may drive the asyncio loop at a time, others wait their turn
_loop_lock = gevent.lock.RLock()

def run_obs(coro):
    with _loop_lock:
        return loop.run_until_complete(coro)


class OBSClient():
    '''Owns the websocket connection to OBS and keeps it healthy'''
    def __init__(self):
        self.ws = None

    def configure(self, ip, port, password):
        '''Point at a new address / password, dropping the old connection if anything changed.
        Returns True if the settings changed'''
        url = 'ws://{}:{}'.format(str(ip or 'localhost').strip(), str(port or '4455').strip())
        password = password or ''
        if self.ws and self.ws.url == url and self.ws.password == password:
            return False
        if self.ws:
            run_obs(self.reset())
        self.ws = simpleobsws.WebSocketClient(url=url, password=password)
        logger.info("OBS connection settings applied: {}".format(url))
        return True

    @property
    def url(self):
        return self.ws.url if self.ws else '(not configured)'

    async def reset(self):
        '''Force the client back to a clean state, even if the socket is half dead'''
        ws = self.ws
        if not ws:
            return
        try:
            await ws.disconnect()
        except Exception:
            pass
        ws.ws = None
        ws.ws_open = False
        ws.identified = False
        ws.recv_task = None

    async def ensure_connected(self):
        '''Returns None when identified with OBS, otherwise a description of the failure'''
        ws = self.ws
        if ws.is_identified():
            return None
        # a session can be left open but never identified (e.g. wrong password), clear it first
        await self.reset()
        try:
            await asyncio.wait_for(ws.connect(), timeout=TIMEOUT)
        except asyncio.TimeoutError:
            return "no response from {} within {}s (check IP / port / firewall)".format(ws.url, TIMEOUT)
        except Exception as ex:
            return "could not reach {} ({}: {})".format(ws.url, type(ex).__name__, ex)
        if not await ws.wait_until_identified(timeout=TIMEOUT) or not ws.is_identified():
            await self.reset()
            return "reached {} but OBS did not accept the login (check password)".format(ws.url)
        logger.info("OBS connected at {}".format(ws.url))
        return None

    async def call_batch(self, requests):
        '''Send requests to OBS, reconnecting once if the connection turns out to be stale.
        Returns (responses, None) on success or (None, error description)'''
        error = await self.ensure_connected()
        if error:
            return None, error
        for attempt in (1, 2):
            try:
                responses = await self.ws.call_batch(
                    requests=requests,
                    timeout=TIMEOUT,
                    halt_on_failure=False,
                    execution_type=simpleobsws.RequestBatchExecutionType.SerialFrame)
                return responses, None
            except Exception as ex:
                # the connection looked alive but OBS did not answer: start again from scratch
                await self.reset()
                if attempt == 2:
                    return None, "OBS did not answer ({}: {})".format(type(ex).__name__, ex)
                logger.info("OBS connection was stale ({}), reconnecting".format(type(ex).__name__))
                error = await self.ensure_connected()
                if error:
                    return None, "connection was stale and reconnect failed: " + error

    async def test(self):
        '''Performs a real round trip to OBS. Returns (success, message)'''
        responses, error = await self.call_batch([
            simpleobsws.Request('GetVersion'),
            simpleobsws.Request('GetCurrentProgramScene'),
            simpleobsws.Request('GetRecordStatus'),
        ])
        if error:
            return False, error
        version, scene, record = responses
        if not version.ok():
            return False, "OBS returned an error: {}".format(version.requestStatus.comment)
        details = "OBS {} / websocket {} at {}".format(
            version.responseData.get('obsVersion', '?'),
            version.responseData.get('obsWebSocketVersion', '?'),
            self.ws.url)
        if scene.ok():
            details += ", scene '{}'".format(scene.responseData.get('currentProgramSceneName', scene.responseData.get('sceneName', '?')))
        if record.ok():
            details += ", recording {}".format('ON' if record.responseData.get('outputActive') else 'off')
        return True, details

    async def change(self, scene, rec_mode):
        '''Switch scene and/or start/stop recording. Returns a list of problems (empty on success)'''
        requests = []
        if scene:
            requests.append(simpleobsws.Request('SetCurrentProgramScene', {'sceneName': scene}))
        if rec_mode == '1':
            requests.append(simpleobsws.Request('StartRecord'))
        elif rec_mode == '2':
            requests.append(simpleobsws.Request('StopRecord'))
        if not requests:
            return []

        responses, error = await self.call_batch(requests)
        if error:
            return [error]
        problems = []
        for request, response in zip(requests, responses):
            if not response.ok():
                # OBS rejected the request (e.g. unknown scene, already recording): retrying will not help
                comment = response.requestStatus.comment or 'error code {}'.format(response.requestStatus.code)
                if request.requestType == 'SetCurrentProgramScene':
                    problems.append("could not switch to scene '{}': {}".format(scene, comment))
                else:
                    problems.append("{} failed: {}".format(request.requestType, comment))
        return problems

    async def disconnect(self):
        if self.ws and self.ws.is_identified():
            await self.reset()
            logger.info("OBS disconnected")


obs_client = OBSClient()


class OBS_Actions():
    def __init__(self, rhapi):
        self._rhapi = rhapi

    def _enabled(self):
        return str(self._rhapi.db.option("obs_enabled")) == '1'

    def _apply_settings(self):
        '''Make the connection match the settings fields. Returns True if they changed'''
        return obs_client.configure(
            self._rhapi.db.option("obs_IP"),
            self._rhapi.db.option("obs_port"),
            self._rhapi.db.option("obs_password"))

    def _set_status(self, status):
        # the live status line needs RotorHazard 4.5.0-beta.1 or later; older versions rely on messages and the log
        if hasattr(self._rhapi.ui, 'update_markdown'):
            try:
                self._rhapi.ui.update_markdown('obs_options', 'obs_status', '**Status:** ' + status)
            except Exception as ex:
                logger.debug("Unable to update OBS status line: {}".format(ex))

    def startup(self, args):
        self._apply_settings()
        if self._enabled():
            self.connectToOBS(args)
        else:
            self._set_status("OBS actions disabled")

    def optionSet(self, args):
        # settings live in the database: pick up changes as soon as they are made
        if args.get('option') in ('obs_IP', 'obs_port', 'obs_password'):
            if self._apply_settings():
                self._set_status("settings changed — click Test OBS Connection to check them")

    def applySettings(self, args=None):
        self._apply_settings()
        self.testOBSConnection()

    def connectToOBS(self, args=None):
        self._apply_settings()
        try:
            error = run_obs(obs_client.ensure_connected())
        except Exception as ex:
            error = "{}: {}".format(type(ex).__name__, ex)
        if error:
            logger.warning("OBS failed to connect: " + error)
            self._set_status("Not connected — " + error)
        else:
            self._set_status("Connected to " + obs_client.url)

    def disconnectFromOBS(self, args=None):
        try:
            run_obs(obs_client.disconnect())
        except Exception as ex:
            logger.debug("OBS disconnect error: {}".format(ex))
        self._set_status("Disconnected")

    def testOBSConnection(self, args=None):
        self._apply_settings()
        try:
            success, details = run_obs(obs_client.test())
        except Exception as ex:
            success, details = False, "test failed ({}: {})".format(type(ex).__name__, ex)

        if success:
            message = "OBS connection OK: " + details
            logger.info(message)
            self._rhapi.ui.message_notify(message)
            self._set_status("Connected — " + details)
        else:
            message = "OBS connection FAILED: " + details
            logger.warning(message)
            self._rhapi.ui.message_alert(message)
            self._set_status("Not connected — " + details)

    def obsMessageEffect(self, action, args):
        if not self._enabled():
            return
        scene = str(action.get('scene') or '').strip()
        rec_mode = str(action.get('record') or '0')

        try:
            problems = run_obs(obs_client.change(scene, rec_mode))
        except Exception as ex:
            problems = ["{}: {}".format(type(ex).__name__, ex)]

        if problems:
            message = "OBS action failed: " + "; ".join(problems)
            logger.warning(message)
            self._rhapi.ui.message_notify(message)
            self._set_status(message)
        else:
            logger.info("OBS action done: scene '{}', recording {}".format(
                scene, {'1': 'start', '2': 'stop'}.get(rec_mode, 'no change')))

    def register_handlers(self, args):
        if 'register_fn' in args:
            for effect in [
                ActionEffect(
                    'OBS Actions',
                    self.obsMessageEffect,
                    [
                        UIField('scene', "OBS Scene", UIFieldType.TEXT),
                        UIField('record', "OBS Record", UIFieldType.SELECT, options=[
                            UIFieldSelectOption(0, "No change"),
                            UIFieldSelectOption(1, "Start recording"),
                            UIFieldSelectOption(2, "Stop recording"),
                        ], value=0),
                    ]
                )
            ]:
                args['register_fn'](effect)

def initialize(rhapi):
    obs = OBS_Actions(rhapi)
    rhapi.events.on(Evt.STARTUP, obs.startup)
    rhapi.events.on(Evt.SHUTDOWN, obs.disconnectFromOBS)
    rhapi.events.on(Evt.OPTION_SET, obs.optionSet)
    rhapi.events.on(Evt.ACTIONS_INITIALIZE, obs.register_handlers)

    rhapi.ui.register_panel('obs_options', 'OBS Actions', 'settings', order=0)
    rhapi.fields.register_option(UIField('obs_IP', 'OBS IP', UIFieldType.TEXT, value='localhost'), 'obs_options')
    rhapi.fields.register_option(UIField('obs_port', 'Port', UIFieldType.TEXT, value='4455'), 'obs_options')
    rhapi.fields.register_option(UIField('obs_password', 'Password', UIFieldType.PASSWORD), 'obs_options')
    rhapi.fields.register_option(UIField('obs_enabled', 'Enable OBS Actions', UIFieldType.CHECKBOX), 'obs_options')
    rhapi.ui.register_quickbutton('obs_options', 'generate_connectin_file', 'Apply Connection Settings', obs.applySettings)
    rhapi.ui.register_quickbutton('obs_options', 'connect_to_obs', 'Connect to OBS Server', obs.connectToOBS)
    rhapi.ui.register_quickbutton('obs_options', 'disconnect_from_obs', 'Disconnect from OBS Server', obs.disconnectFromOBS)
    rhapi.ui.register_quickbutton('obs_options', 'test_obs_connection', 'Test OBS Connection', obs.testOBSConnection)
    if hasattr(rhapi.ui, 'update_markdown'):
        rhapi.ui.register_markdown('obs_options', 'obs_status', '**Status:** not connected yet')
