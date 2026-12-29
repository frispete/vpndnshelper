#!/usr/bin/python3
"""
Synopsis: watch dnsmasq-forwarders and adjust dnsmasq configuration dynamically

Usage: {appname} [-hVv][-l log]
       -h, --help           this message
       -V, --version        print version and exit
       -v, --verbose        verbose mode (cumulative)
       -l, --logfile=fname  log to this file

Defaults (supply deviating values via environment):
FORWARDERS: {forwarders}
VPNDNSCONF: {vpndnsconf}
DNSSERVICE: {dnsservice}
HOOKDIR:    {hookdir}

Copyright:
(c)2021 by {author}

License:
{license}
"""
#
# vim:set et ts=8 sw=4:
#

__version__ = '0.0.4'
__author__ = 'Hans-Peter Jansen <hans-peter.jansen@suse.com>'
__license__ = 'GNU GPL v2 - see http://www.gnu.org/licenses/gpl2.txt for details'
__homepage__ = 'https://github.com/frispete/vpndnshelper'


import os
import re
import sys
import stat
import time
import shutil
import getopt
import signal
import logging
import ipaddress
import pyinotify
import subprocess

# exit codes
OPT_ERROR = 1
IO_ERROR = 2
INTR_ERROR = 4

class gpar:
    """Global parameter class"""
    appdir, appname = os.path.split(sys.argv[0])
    if appdir == '.':
        appdir = os.getcwd()
    if appname.endswith('.py'):
        appname = appname[:-3]
    version = __version__
    author = __author__
    license = __license__
    homepage = __homepage__
    loglevel = logging.WARNING
    logfile = '-'
    pid = os.getpid()
    forwarders = os.environ.get('FORWARDERS', '/run/dnsmasq-forwarders.conf')
    vpndnsconf = os.environ.get('VPNDNSCONF', '/etc/dnsmasq.d/vpndnshelper.conf')
    dnsservice = os.environ.get('DNSSERVICE', 'systemctl restart dnsmasq.service')
    hookdir = os.environ.get('HOOKDIR', '/etc/vpndnshelper.d')
    # internal
    vpn_ns_start_tag = '# VPN DNS server'
    vpn_ns_end_tag = '# VPN DNS revres'

    ns_pattern = re.compile(r'''
        ^                   # anchor at start
        nameserver          # nameserver entry
        \s+                 # space(s)
        (?P<ip>[\d\.:]+)    # ip address
        $                   # anchor at end
    ''', re.VERBOSE)

    vpn_ns_pattern = re.compile(r'''
        ^                   # anchor at start
        (?P<enable>[#]?)    # optional #
        (?P<tag>server=)    # server entry
        (?P<names>/.*/+)    # /vpndomain.tld/
        (?P<ip>[\d\.:]+)    # ip address
        $                   # anchor at end
    ''', re.VERBOSE)

    local_server = set()
    vpn_ns = set()
    # hooks
    hooktimeout = 30
    hookignore = ('~', '.orig', '.bak', '.swp', '.rpmsave', '.rpmnew', '.rpmorig')


log = logging.getLogger(gpar.appname)


stdout = lambda *msg: print(*msg, file = sys.stdout, flush = True)
stderr = lambda *msg: print(*msg, file = sys.stderr, flush = True)


def exit(ret = 0, msg = None, usage = False):
    """Terminate process with optional message and usage """
    if msg:
        stderr('{}: {}'.format(gpar.appname, msg))
    if usage:
        stderr(__doc__.format(**gpar.__dict__))
    sys.exit(ret)


def setup_logging(loglevel, logfile):
    """Setup various aspects of logging facility"""
    logconfig = dict(
        level = loglevel,
        format = '%(asctime)s %(levelname)5s: [%(name)s] %(message)s',
        datefmt = '%Y-%m-%d %H:%M:%S',
    )
    if not logfile == '-':
        logconfig['filename'] = logfile
    logging.basicConfig(**logconfig)


def rstrip(line, lst = ' \t\r\n'):
    """Strip whitespace and line breaks from line end"""
    items = list(lst)
    while line and line[-1] in items:
        line = line[:-1]
    return line


def sstrlist(it, sep = ', '):
    """Return a sorted string with it elements mapped to str, concatenated by sep"""
    return sep.join(sorted(map(str, it)))


def ts2time(ts):
    """Convert a timestamp since epoch into human readable form"""
    return time.asctime(time.localtime(ts))


def file_sig(fname):
    """Return a signature of a file to detect changes

    The mtime alone is too coarse: two writes in the same clock tick look the
    same, and a file replaced by rename keeps its name. Inode and size help."""
    st = os.stat(fname)
    return st.st_ino, st.st_size, st.st_mtime_ns


def get_ns(fname):
    """Fetch nameserver entries from a file, e.g. /etc/resolv.conf"""
    log.debug('fetch nameserver from {}'.format(fname))
    ns = set()
    with open(fname) as fd:
        for line in fd:
            m = gpar.ns_pattern.match(line)
            if m:
                try:
                    ip = ipaddress.ip_address(m['ip'])
                except ipaddress.AddressValueError as e:
                    log.error('{} is not a valid ip-address'.format(m['ip']))
                else:
                    ns.add(ip)
    if ns:
        log.debug('nameserver: {}'.format(sstrlist(ns)))
    return ns


def read_conf(fname):
    """Return the lines of the dnsmasq config file without line breaks"""
    with open(fname) as fd:
        return [rstrip(line) for line in fd]


def vpn_section(lines):
    """Return (start, end) of the lines between the VPN DNS tags (end exclusive)

    Without the end tag, the section extends to the end of the file."""
    start = end = None
    for idx, line in enumerate(lines):
        if start is None:
            if line.startswith(gpar.vpn_ns_start_tag):
                start = idx + 1
        elif line.startswith(gpar.vpn_ns_end_tag):
            end = idx
            break
    if start is None:
        return None
    return start, len(lines) if end is None else end


def enabled_vpn_ns(fname = None):
    """Return the set of VPN nameserver, that are enabled in the dnsmasq config file"""
    lines = read_conf(fname or gpar.vpndnsconf)
    section = vpn_section(lines)
    ns = set()
    if section:
        for line in lines[slice(*section)]:
            m = gpar.vpn_ns_pattern.match(line)
            if m and not m['enable']:
                try:
                    ns.add(ipaddress.ip_address(m['ip']))
                except ValueError:
                    log.error('{} is not a valid ip-address'.format(m['ip']))
    return ns


def render_vpn_ns(lines, enable, nameserver):
    """Return lines with the VPN nameserver entries enabled or disabled

    Only the lines between the VPN DNS tags are considered. If enabling, the
    first server= line is used as template for all entries, the other server=
    lines of the section are replaced. If disabling, the server= lines are
    commented out. Everything else stays untouched."""
    section = vpn_section(lines)
    if not section:
        log.error('no "{}" section found'.format(gpar.vpn_ns_start_tag))
        return lines
    start, end = section
    body = []
    done = False
    for line in lines[start:end]:
        m = gpar.vpn_ns_pattern.match(line)
        if not m:
            body.append(line)
        elif enable:
            if not done:
                # we process all enabled ns at once here
                fdict = m.groupdict()
                for ns in sorted(nameserver):
                    fdict['ip'] = str(ns)
                    body.append('{tag}{names}{ip}'.format(**fdict))
                done = True
            # else: suppress further matches
        else:
            fdict = m.groupdict()
            fdict['enable'] = '#'
            body.append('{enable}{tag}{names}{ip}'.format(**fdict))
    if enable and not done:
        log.error('no server= template line in the VPN DNS section')
        return lines
    return lines[:start] + body + lines[end:]


def write_conf(fname, lines):
    """Replace fname atomically, keep mode and owner, and keep the old version as fname~"""
    st = os.stat(fname)
    dirname, basename = os.path.split(fname)
    tmp = os.path.join(dirname, '.' + basename + '.tmp')
    with open(tmp, 'w') as fd:
        fd.write('\n'.join(lines) + '\n')
        fd.flush()
        os.fsync(fd.fileno())
    os.chmod(tmp, stat.S_IMODE(st.st_mode))
    try:
        os.chown(tmp, st.st_uid, st.st_gid)
    except PermissionError:
        pass
    shutil.copy2(fname, fname + '~')
    os.replace(tmp, fname)


def update_vpn_ns(enable, nameserver = set()):
    """Update nameserver entries in dnsmasq config file and restart dnsmasq

    Returns True, if the file was changed. Nothing is written and dnsmasq isn't
    restarted, if the file is already in the requested state."""
    if enable and not nameserver:
        log.error('cannot enable without any nameserver')
        return False
    fname = gpar.vpndnsconf
    lines = read_conf(fname)
    new = render_vpn_ns(lines, enable, nameserver)
    if new == lines:
        log.debug('{} is up to date'.format(fname))
        return False
    if enable:
        log.info('enable vpn nameserver {} in {}'.format(sstrlist(nameserver), fname))
    else:
        log.info('disable vpn nameserver in {}'.format(fname))
    log.info('replace {}'.format(fname))
    write_conf(fname, new)
    # restart dnsmasq service
    log.info('execute "{}"'.format(gpar.dnsservice))
    subprocess.call(gpar.dnsservice.split())
    return True


def run_hooks(state, vpn_ns, local_server):
    """Run the hooks in HOOKDIR/<state>.d, state is 'up' or 'down'

    Executable files are run in sorted order (like run-parts) with the
    environment variables VPN_STATE, VPN_NAMESERVER and LOCAL_NAMESERVER. A
    hook must be owned by the user running us and not be writable by others.
    Hooks are expected to be idempotent: they are also run on startup, if the
    VPN is up (up) or a stale config was reset (down), and again if the VPN
    nameserver change. Errors and timeouts are logged, but never fatal. Hooks
    run in their own process group, which is killed after a timeout."""
    hookdir = os.path.join(gpar.hookdir, state + '.d')
    try:
        names = sorted(os.listdir(hookdir))
    except FileNotFoundError:
        return
    except OSError as e:
        log.error('cannot read {}: {}'.format(hookdir, e))
        return
    env = dict(os.environ)
    env.update(
        VPN_STATE = state,
        VPN_NAMESERVER = ' '.join(sorted(map(str, vpn_ns))),
        LOCAL_NAMESERVER = ' '.join(sorted(map(str, local_server))),
    )
    for name in names:
        path = os.path.join(hookdir, name)
        if name.startswith('.') or name.endswith(gpar.hookignore):
            continue
        try:
            st = os.stat(path)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode) or not os.access(path, os.X_OK):
            log.debug('skip {}: not an executable file'.format(path))
            continue
        if st.st_uid != os.geteuid() or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            log.warning('skip {}: must be owned by uid {} and not be writable by others'.format(
                path, os.geteuid()))
            continue
        log.info('run hook {}'.format(path))
        try:
            proc = subprocess.Popen([path], env = env, stdin = subprocess.DEVNULL,
                stdout = subprocess.PIPE, stderr = subprocess.STDOUT,
                universal_newlines = True, start_new_session = True)
        except OSError as e:
            log.error('cannot run {}: {}'.format(path, e))
            continue
        try:
            output, _ = proc.communicate(timeout = gpar.hooktimeout)
        except subprocess.TimeoutExpired:
            # kill the whole process group, children would keep the pipe open
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            output, _ = proc.communicate()
            log.error('{} timed out after {} seconds'.format(path, gpar.hooktimeout))
        else:
            if proc.returncode:
                log.warning('{} returned {}'.format(path, proc.returncode))
        for line in output.splitlines():
            log.info('{}: {}'.format(name, line))


def reconcile():
    """Determine the VPN state at startup from the dnsmasq config and the forwarders

    The config file survives a crash or power loss, while /run is gone: if VPN
    nameserver are enabled, but the forwarders don't list them, the VPN is down,
    and the config is stale. If they are still listed (we were restarted with the
    VPN up), the VPN nameserver must not be mistaken as local ones.

    Returns (set of active VPN nameserver, set of local nameserver, stale),
    stale is True, if a stale config was reset."""
    forwarders = get_ns(gpar.forwarders)
    enabled = enabled_vpn_ns()
    if enabled:
        if enabled <= forwarders:
            log.info('vpn nameserver {} still active'.format(sstrlist(enabled)))
            return enabled, forwarders - enabled, False
        log.warning('stale vpn nameserver {} found in {}, but not in {}: reset'.format(
            sstrlist(enabled), gpar.vpndnsconf, gpar.forwarders))
        update_vpn_ns(False)
        return set(), forwarders, True
    return set(), forwarders, False


def startup():
    """Determine the initial state, and run the hooks, that match it

    Returns (set of active VPN nameserver, set of local nameserver)."""
    vpn_ns, local_server, stale = reconcile()
    if vpn_ns:
        run_hooks('up', vpn_ns, local_server)
    elif stale:
        run_hooks('down', set(), local_server)
    return vpn_ns, local_server


class ForwardHandler(pyinotify.ProcessEvent):
    """Process specific pyinotify events, kick vpn ns updates, and restart dnsmasq"""
    def my_init(self, par):
        self.forwarders = par.forwarders
        self.forwarders_sig = getattr(par, 'forwarders_sig', None) or file_sig(self.forwarders)
        log.debug('forwarders ts: {}'.format(ts2time(self.forwarders_sig[2] / 1e9)))
        self.local_server = par.local_server
        self.vpn_ns = set(par.vpn_ns)
        self.vpn = bool(self.vpn_ns)

    def check_forwarders(self):
        if self.forwarders_sig != file_sig(self.forwarders):
            # everything beyond the local nameserver belongs to the VPN
            ns = get_ns(self.forwarders) - self.local_server
            if ns:
                log.debug('new nameserver found: {}'.format(sstrlist(ns)))
                update_vpn_ns(True, ns)
                if ns != self.vpn_ns:
                    self.vpn_ns = ns
                    self.vpn = True
                    run_hooks('up', ns, self.local_server)
            elif self.vpn:
                log.debug('vpn nameserver disappeared')
                update_vpn_ns(False)
                self.vpn_ns = set()
                self.vpn = False
                run_hooks('down', set(), self.local_server)
            self.forwarders_sig = file_sig(self.forwarders)
            log.debug('forwarders ts: {}'.format(ts2time(self.forwarders_sig[2] / 1e9)))

    def process_event(self, event):
        if event.pathname == self.forwarders:
            # on fast systems, avoid a race between inotify events and ts actualization 
            time.sleep(0.1)
            log.debug('check {}'.format(event.pathname))
            self.check_forwarders()

    def process_IN_CLOSE_WRITE(self, event):
        log.debug('close_write {}'.format(event.pathname))
        self.process_event(event)

    def process_IN_CLOSE_NOWRITE(self, event):
        log.debug('close_nowrite {}'.format(event.pathname))
        self.process_event(event)


def run():
    """Watch /run for close events"""
    log.info('started with pid {pid} in {appdir}'.format(**gpar.__dict__))
    # remember the state of the forwarders first, changes during startup are caught below
    gpar.forwarders_sig = file_sig(gpar.forwarders)
    # the VPN state is derived from the dnsmasq config and the forwarders,
    # a stale config left behind by a crash is reset here
    gpar.vpn_ns, gpar.local_server = startup()
    wm = pyinotify.WatchManager()
    mask = pyinotify.IN_CLOSE_WRITE | pyinotify.IN_CLOSE_NOWRITE
    handler = ForwardHandler(par = gpar)
    notifier = pyinotify.Notifier(wm, handler)
    wm.add_watch(os.path.dirname(gpar.forwarders), mask)
    handler.check_forwarders()
    notifier.loop()


def cleanup():
    """Cleanup: make sure, redirection is disabled on exit, and dnsmasq is restarted"""
    update_vpn_ns(False)


def sighandler(signum, frame):
    """Signal handler to gracefully exit the process"""
    if signum == signal.SIGTERM:
        signum = 0
    else:
        log.warning('process interrupted: %s', signum)
    cleanup()
    # avoid signal loop
    os._exit(signum)


def main(argv = None):
    """Command line interface and console script entry point."""
    if argv is None:
        argv = sys.argv[1:]

    try:
        optlist, args = getopt.getopt(argv, 'hVvl:',
            ('help', 'version', 'verbose', 'logfile=')
        )
    except getopt.error as msg:
        exit(OPT_ERROR, msg, True)

    for opt, par in optlist:
        if opt in ('-h', '--help'):
            exit(usage = True)
        elif opt in ('-V', '--version'):
            exit(msg = 'version {}'.format(gpar.version))
        elif opt in ('-v', '--verbose'):
            if gpar.loglevel > logging.DEBUG:
                gpar.loglevel -= 10
        elif opt in ('-l', '--logfile'):
            gpar.logfile = par

    setup_logging(gpar.loglevel, gpar.logfile)

    for fn, mode, err in (
            (gpar.forwarders, os.R_OK, 'readable'),
            (gpar.vpndnsconf, os.W_OK, 'writable'),
        ):
        if not os.access(fn, mode):
            exit(IO_ERROR, 'mandatory file {} isn\'t {}'.format(fn, err))

    for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGQUIT,
                signal.SIGPIPE, signal.SIGTERM):
        signal.signal(sig, sighandler)

    ret = 0
    try:
        run()
    except SystemExit:
        pass
    except:
        log.exception('internal error:')
        cleanup()
        ret = INTR_ERROR
    return ret


if __name__ == '__main__':
    sys.exit(main())

