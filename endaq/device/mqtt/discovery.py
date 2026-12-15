"""
Find an enDAQ MQTT broker.

The simplest way to find an enDAQ MQTT broker is using `findBrokers()`. You
may need to call the function more than once to catch all the mDNS messages,
as the mDNS messages arrive asynchronously.

The more reliable way to find enDAQ MQTT brokers is to create an `MDNSFinder`
object and leave it running to collect mDNS messages. This is functionally
the same as calling `findBrokers()` more than once, but allows more control.
For best results, allow several seconds between starting the instance and
getting its list of brokers.

Note that `MDNSFinder` callbacks differ from the callbacks used in arguments
elsewhere (e.g., command interface methods); they are called when the list
of mDNS services changes, as opposed to being a means of interrupting
long-running functions.
"""

import copy
from dataclasses import dataclass, asdict
from fnmatch import fnmatchcase
import inspect
import logging
import re
from threading import RLock, Timer
from time import sleep, time
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
import warnings
import weakref

from zeroconf import IPVersion, Zeroconf, ServiceBrowser, ServiceInfo, ServiceStateChange

from endaq.device.util import synchronized, levenshtein


logger = logging.getLogger(__name__)


__all__ = ("MDNSInfo", "MDNSFinder", "findBrokers", "getBroker")

# ===========================================================================
#
# ===========================================================================

# DEFAULT_NAME = "enDAQ Remote Interface._endaq._tcp.local."
DEFAULT_NAME = "Data Collection Box Interface._endaq._tcp.local."
DEFAULT_NAMES = ["enDAQ Remote Interface*._endaq._tcp.local.",
                 "Data Collection Box Interface*._endaq._tcp.local."]
SERVICE_TYPE = "_endaq._tcp.local."

# Cached `MDNSFinder` instances, keyed by service type
MDNS_FINDERS: Dict[str, "MDNSFinder"] = weakref.WeakValueDictionary()

KEEPALIVE = 1800

#: IP version(s) used for mDNS discovery. `IPVersion.All` listens on both
#: the IPv4 (224.0.0.251) and IPv6 (ff02::fb) mDNS multicast groups.
MDNS_IP_VERSION = IPVersion.All
TIMEOUT = 5

# ===========================================================================
#
# ===========================================================================


# noinspection deprecation
@dataclass
class MDNSInfo:
    """
    Dataclass for organizing info about mDNS services

    :param name: Root name of mDNS service name, excluding service type
        (e.g., ``name`` from ``name._endaq._tcp.local.``).
    :param serviceType: The mDNS service name name of mDNS name (e.g.,
        ``._endaq._tcp.local.`` from ``name._endaq._tcp.local.``).
    :param host: A list of the service's advertised IP addresses. Generally,
        only the first item is used
    :param port: The advertised service's port number.
    :param server: The advertised service's resolvable server name.
    :param properties: Properties advertised by the mDNS host.
    """
    name: str
    serviceType: str
    host: List[str]
    port: int
    server: str
    properties: Dict[bytes, Optional[bytes]]


    # For backwards compatibility with earlier version that returned brokers as dicts.
    # These will be removed in the future.

    def _asdict(self) -> Dict[str, Any]:
        warnings.warn("mDNS info now returned as an MDNSInfo object; dict methods will be deprecated",
                      DeprecationWarning)
        return asdict(self)

    def __getitem__(self, k):
        return self._asdict()[k]

    def get(self, *args):
        return self._asdict().get(*args)

    def keys(self):
        return self._asdict().keys()

    def values(self):
        return self._asdict().values()

    def items(self):
        return self._asdict().values()


class MDNSFinder:
    """
    Object to handle searching for mDNS hosts. Most of the work is handled
    by Zeroconf in the background.
    """

    def __init__(self,
                 serviceType: str = SERVICE_TYPE,
                 timeout: Union[float, int] = TIMEOUT,
                 keepalive: Union[float, int] = KEEPALIVE,
                 ipVersion: IPVersion = MDNS_IP_VERSION):
        """
        Object to handle searching for mDNS hosts. Most of the work is handled
        by Zeroconf in the background.

        :param serviceType: The service type to find. Each `MDNSFinder`
            instance scans for a single service type.
        :param timeout: How many seconds to wait while querying for mDNS host
            info before giving up.
        :param keepalive: The time to keep the `MDNSFinder` object running
            between uses.
        :param ipVersion: The IP version(s) on which to listen for mDNS
            traffic. If IPv6 multicast is unavailable on this host, the
            finder falls back to IPv4 only.
        """
        self.serviceType = serviceType
        self.ipVersion = ipVersion
        self.timeout = timeout
        self._timeout_ms = int(timeout * 1000)
        self._keepalive = keepalive
        self._callbacks: set[weakref.ReferenceType] = set()

        self._zc = None                        # Holder for Zeroconf object
        self._browser = None                   # Holder for serviceBrowser
        self._found: Dict[str, MDNSInfo] = {}  # Dict of mDNS items indexed by full name
        self._lastReported: List[MDNSInfo] = []  # Devices in last callback
        self.lastUpdated = 0

        self._synchronized_lock = RLock()  # Same as used in the `@synchronized` decorator
        self._lifeTimer = Timer(keepalive, self.stop)  # Auto shutdown timer
        self._callbackTimer = Timer(1, lambda: None)  # Limits number of callbacks per second
        self._watchdogTimer = Timer(120, self._checkBrowser)  # To restart if zeroconf fails

        self.startTime = 0


    def __repr__(self) -> str:
        # noinspection broad-exception
        try:
            active = 'active' if self.active else 'inactive'
            return f'<{type(self).__name__} {self.serviceType!r} ({active}) at {hex(id(self))}>'
        except Exception as err:
            # __repr__() should never completely fail, so:
            logger.error(f'repr() failed: {err!r}', exc_info=True)
            return super().__repr__()


    @property
    def active(self) -> bool:
        """ Is the `MDNSFinder` currently running? """
        try:
            if self._zc is None or self._browser is None:
                return False
            return self._zc.started and self._browser.is_alive()
        except AttributeError:
            return False


    @property
    def keepalive(self) -> Union[float, int, None]:
        """ Time to keep the finder active after its last use.
        """
        return self._keepalive


    @keepalive.setter
    def keepalive(self, lifetime: Union[float, int]):
        self._lifeTimer.cancel()
        self._keepalive = lifetime
        self._resetKeepaliveTimer()


    @synchronized
    def _cleanCallbacks(self):
        """ Remove 'dead' callbacks (methods of deleted objects, etc.)
        """
        for dead in [x for x in self._callbacks if x() is None]:
            self._callbacks.remove(dead)


    @property
    @synchronized
    def callbacks(self) -> tuple[Callable, ...]:
        """ List of all active callbacks.
        """
        self._cleanCallbacks()
        return tuple(c() for c in self._callbacks if c() is not None)


    @synchronized
    def addCallback(self, callback: Callable[[List[MDNSInfo]], None]):
        """
        Add a function to be called whenever the mDNS advertising updates
        (e.g., a broker advertisement goes up or comes down). The function
        should take one argument: a list of active brokers as `MDNSInfo`.
        Note: when there are multiple callbacks, the order of execution is
        arbitrary. If a specific sequence is required, implement it in a
        single callback.

        Note that this callback is not the same as the `callback` argument
        used elsewhere (primarily in command interfaces).

        :param callback: The callback function to add.
        """
        self._cleanCallbacks()
        if inspect.ismethod(callback):
            self._callbacks.add(weakref.WeakMethod(callback))
        elif callable(callback):
            self._callbacks.add(weakref.ref(callback))
        else:
            raise TypeError(f'argument should be callable, not {type(callback)}')


    @synchronized
    def removeCallback(self, callback: Callable):
        """
        Remove a callback function added with `addCallback()`.

        :param callback: The callback function to remove.
        """
        remove = None
        for c in self._callbacks:
            if c() == callback:
                remove = c
                break
        self._callbacks.remove(remove)


    @synchronized
    def clearCallbacks(self):
        """ Remove all callback functions.
        """
        self._callbackTimer.cancel()
        self._callbacks.clear()


    def _startTimer(self,
                    name: str,
                    duration: Union[float, int],
                    callback: Callable) -> Timer:
        """ Create and start a Timer.
        """
        timer = Timer(duration, callback)
        timer.daemon = True
        timer.name = f'{name}{timer.name}'
        timer.start()
        return timer


    def _resetKeepaliveTimer(self):
        """ Start/restart the automatic stop timer.
        """
        self._lifeTimer.cancel()
        if self._keepalive is not None:
            self._lifeTimer = self._startTimer('Reset', self._keepalive, self.stop)


    def _restartWatchdog(self):
        self._watchdogTimer.cancel()
        self._watchdogTimer = self._startTimer('Watchdog', 120, self._checkBrowser)


    @synchronized
    def _checkBrowser(self):
        """
        Called by the watchdog timer. Restart Zeroconf if it has failed.
        """
        if self.active:
            self._restartWatchdog()
            return
        logger.debug('zeroconf.ServiceBrowser died; restarting MDNSFinder...')
        self.restart()


    def _callback(self):
        """
        Wrapper to execute all the callback functions with an
        up to date list. It is called after a delay when service
        states change.
        """
        brokers = self.getBrokerList()

        if brokers == self._lastReported:
            return

        for callback in self._callbacks:
            try:
                # weakref; call to get actual callback function
                c = callback()
                if c is not None:
                    # noinspection calling-non-callable
                    c(brokers)
            except Exception as e:
                logger.exception(e)
        self._lastReported = brokers


    def _onServiceStateChange(self,
                              zeroconf: Zeroconf,
                              service_type: str,
                              name: str,
                              state_change: ServiceStateChange):
        """
        Called by Zeroconf serviceBrowser when an mDNS is added, removed,
        or updated. Do not change these parameters or names! They are
        required by Zeroconf.
        """
        # Note: this method explicitly uses the lock typically created/used
        # by the `@synchronized` decorator; `get_service_info()` may take
        # time, and only the dict access before/after needs to block.

        self.lastUpdated = time()

        try:
            if state_change == ServiceStateChange.Removed and name in self._found:
                with self._synchronized_lock:
                    del self._found[name]
            else:
                info = zeroconf.get_service_info(service_type, name, timeout=self._timeout_ms)
                if info:
                    with self._synchronized_lock:
                        self._found[info.name] = parseServiceInfo(info)
                else:
                    logger.debug(f"getinfo failed for {name} ({service_type}) ")
                    return

            if self._callbacks and not self._callbackTimer.is_alive():
                self._callbackTimer = self._startTimer('Callback', 1, self._callback)

        except Exception as e:
            logger.exception(e)


    @synchronized
    def start(self):
        """
        Start searching for the specified mDNS service types.
        """
        self._resetKeepaliveTimer()

        if self.active:
            return

        self._restartWatchdog()

        try:
            self._zc = Zeroconf(ip_version=self.ipVersion)
        except OSError as err:
            if self.ipVersion == IPVersion.V4Only:
                raise
            logger.warning(f'Could not start mDNS on IPv6 ({err!r}); '
                           'falling back to IPv4 only')
            self.ipVersion = IPVersion.V4Only
            self._zc = Zeroconf(ip_version=self.ipVersion)
        self._browser = ServiceBrowser(
            zc=self._zc,
            type_=[self.serviceType],
            handlers=[self._onServiceStateChange],
        )

        self.startTime = time()
        self.lastUpdated = 0


    @synchronized
    def stop(self):
        """
        Close out the search and delete all results.
        """
        self._watchdogTimer.cancel()
        self._lifeTimer.cancel()
        self._callbackTimer.cancel()
        try:
            self._browser.cancel()
            self._zc.close()
        except AttributeError:
            pass
        self._zc = None
        self._browser = None
        self._found.clear()


    @synchronized
    def getBrokerDict(self) -> Dict[str, MDNSInfo]:
        """
        Get a dictionary of discovered brokers, keyed by name.

        :returns: A dictionary of the brokers.
        """
        self.start()
        return copy.deepcopy(self._found)


    def getBrokerList(self) -> List[MDNSInfo]:
        """
        Get a list of advertised brokers.

        :returns: list of the brokers
        """
        return sorted(self.getBrokerDict().values(), key=lambda x: x.name)


    @synchronized
    def restart(self, min_lifetime: int = 5):
        """
        Stop and restart the discovery process unless it has already been
        started within min_lifetime seconds

        :param min_lifetime: Don't kill the previous process if it was
            started min_lifetime seconds ago
        """
        if time() - self.startTime < min_lifetime:
            self._resetKeepaliveTimer()
            return

        self.stop()
        self.start()


def splitServiceName(serviceName: str) -> Tuple[str, str]:
    """
    Split a full mDNS name (including service) into the base name and the
    service name. So ``"name._endaq._tcp.local."`` becomes ``"name"`` and
    ``"_endaq._tcp.local."``.
    """
    if m := re.match(r"(.+)\.(.+\._tcp\.local\.)", serviceName):
        return m.groups()
    return serviceName, SERVICE_TYPE


def fullServiceName(service: Union[str, dict, MDNSInfo]) -> str:
    if isinstance(service, str):
        n, t = splitServiceName(service)
        return f"{n}.{t}"
    elif isinstance(service, dict):
        return f'{service["name"]}.{service["serviceType"]}'
    return f'{service.name}.{service.serviceType}'


def parseServiceInfo(info: ServiceInfo) -> MDNSInfo:
    """
    Parse `zeroconf.ServiceInfo` into an `MDNSInfo` object.
    """
    name, serviceType = splitServiceName(info.name)
    # Scoped addresses keep the interface ID on IPv6 link-local addresses
    # (e.g., 'fe80::1%2'), without which they cannot be connected to.
    addr = info.parsed_scoped_addresses()
    # Some services' properties contain null keys
    props = {k: v for k, v in info.properties.items() if k}
    return MDNSInfo(name=name, serviceType=serviceType,
                    host=addr, port=info.port, server=info.server,
                    properties=props)


def getBroker(name: str = DEFAULT_NAME,
              limit: Union[float, int] = 5,
              scantime: Union[float, int] = 2,
              timeout: Union[float, int] = 5,
              callback: Optional[Callable] = None,
              keepalive: Union[float, int] = 1800.0,
              protocol: str = 'mqtt') -> MDNSInfo:
    """
    Find a specific enDAQ-advertised MQTT Broker by name. The closest match
    will be returned.

    :param name: The name of the broker to find.
    :param limit: The maximum number of differences between the given name
        and a broker name to be considered a match. `None` will return
        the first broker discovered.
    :param scantime: The minimum time (in seconds) to scan for brokers. If
        any brokers are discovered in this time, they will be returned.
    :param timeout: The maximum time (in seconds) to scan for brokers, if
        none were found in `scantime`.
    :param callback: A function to call repeatedly while scanning. If the
        callback returns `True`, the wait for a response will be cancelled.
        The callback function should require no arguments.
    :param keepalive: If `True`, keep the mDNS finding object open for
        later use (this can make subsequent discovery faster and more
        accurate).
    :param protocol: The advertised broker's self-reported protocol.
    :returns: A `MDNSInfo` object.
    """
    _, serviceType = splitServiceName(name)
    broker_list = findBrokers(serviceType=serviceType, scantime=scantime,
                              timeout=timeout, callback=callback,
                              keepalive=keepalive, protocol=protocol)
    if not broker_list:
        return None

    fullname = fullServiceName(name)
    broker_list = [(levenshtein(fullServiceName(x.name), fullname), x) for x in broker_list]
    broker = min(broker_list, key=lambda x: x[0])
    if limit is None or broker[0] <= limit:
        return broker[0]
    return None


def findBrokers(*patterns: str,
                serviceType: str = SERVICE_TYPE,
                scantime: Union[float, int] = 2,
                timeout: Union[float, int] = TIMEOUT,
                callback: Optional[Callable] = None,
                keepalive: Union[float, int] = KEEPALIVE,
                protocol: str = 'mqtt') -> List[MDNSInfo]:
    """
    Find enDAQ-advertised MQTT Brokers.

    :param patterns: Zero or more MQTT Broker names (multiple positional
        arguments). Glob-like wildcards may be used (case-sensitive).
        No positional arguments or `None` will return all MQTT brokers.
    :param serviceType: The service type to find.
    :param scantime: The *minimum* time (in seconds) to scan for brokers. If
        any brokers are discovered in this time, they will be returned.
    :param timeout: The *maximum* time (in seconds) to scan for brokers, if
        none were found in `scantime`.
    :param callback: A function to call repeatedly while scanning. If the
        callback returns `True`, the wait for a response will be cancelled.
        The callback function should require no arguments.
    :param keepalive: If `True`, keep the mDNS finding object open for
        later use (this can make subsequent discovery faster and more
        accurate).
    :param protocol: The advertised broker's self-reported protocol.
    :returns: A list of MQTT Brokers.
    """
    scanDeadline = time() + scantime
    deadline = time() + timeout
    broker_list = []
    protocol = bytes(protocol, 'utf-8') if protocol is not None else None

    if serviceType not in MDNS_FINDERS:
        finder = MDNSFinder(serviceType, timeout=timeout, keepalive=keepalive)
        MDNS_FINDERS[serviceType] = finder
    else:
        finder = MDNS_FINDERS[serviceType]

    finder.start()

    while time() < deadline:
        broker_list = finder.getBrokerList()

        if protocol is not None:
            broker_list = [broker for broker in broker_list
                           if fnmatchcase(broker.properties.get(b'protocol', b'mqtt'), protocol)]

        if patterns and patterns[0]:
            broker_list = [broker for broker in broker_list
                           if any(fnmatchcase(broker.name, p) for p in patterns)]

        if (broker_list and time() > scanDeadline) or (callback and callback()):
            break

        sleep(0.1)


    return broker_list


if __name__ == "__main__":
    """
    Just print added and removed mDNS items.
    """
    finder = MDNSFinder()
    finder.start()
    hosts = {}
    print(f"Scanning for mDNS Hosts:")
    while True:
        old_hosts = hosts
        hosts = finder.getBrokerDict()
        alive = []
        for host_id in hosts:
            if host_id in old_hosts:
                alive.append(host_id)
            else:
                print(f"Found new host: {host_id} at {hosts[host_id].host}")
        dead = [x for x in old_hosts if x not in alive]
        for host_id in dead:
            print(f"Host removed: {host_id} at {old_hosts[host_id].host}")
