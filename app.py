#!/usr/bin/env python3
"""
Simple Flask backend for Docker container management.
Provides REST API endpoints for restarting and recreating containers.
"""

from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS
import subprocess
import logging
import os
import json
import uuid
import queue
import urllib.parse
import threading
import sqlite3
import time
import shutil
import glob
import re
from datetime import datetime, timedelta
import requests
from croniter import croniter
from zoneinfo import ZoneInfo

app = Flask(__name__, static_folder='static')
CORS(app)  # Enable CORS for frontend requests

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Review copy of a PR (agent-bus README § "Preview containers"): read-only. Every non-GET
# request is refused, so a preview can never restart, recreate, download or share anything.
PREVIEW_MODE = os.environ.get('PREVIEW_MODE') == '1'


@app.before_request
def _preview_read_only():
    if PREVIEW_MODE and request.method not in ('GET', 'HEAD', 'OPTIONS'):
        return jsonify({'error': 'This is a read-only PR preview; actions are disabled.'}), 403

# ── Download paths config ──────────────────────────────────────────────────────
_PATHS_FILE = '/home/brandon/projects/Dashboard/download_paths.json'
_PATHS_DEFAULT = {
    'ytdlp': {
        'adult_video': '/mnt/boston/media/other/Videos/Full',
        'adult_short': '/mnt/boston/media/other/Videos/Short',
        'video':       '/mnt/boston/media/videos/social',
        'music':       '/mnt/boston/media/music',
        'kids_video':  '/mnt/boston/media/kid-media/Videos',
        'kids_audio':  '/mnt/boston/media/kid-media/Podcasts',
        'kids_music':  '/mnt/boston/media/kid-media/Music',
    },
    'gallery': {
        'adult':   '/mnt/boston/media/other/Pictures',
        'library': '/mnt/boston/media/pictures/library/images',
    }
}

def load_paths():
    try:
        with open(_PATHS_FILE) as f:
            return json.load(f)
    except Exception:
        return _PATHS_DEFAULT

def save_paths(data):
    with open(_PATHS_FILE, 'w') as f:
        json.dump(data, f, indent=2)

# Dagu (scheduled jobs). Links use the Tailscale URL; the health probe uses
# localhost because curling the Tailscale IP from the server itself times out.
DAGU_URL = os.environ.get('DAGU_URL', 'http://100.69.184.113:8014').rstrip('/')
DAGU_API_URL = os.environ.get('DAGU_API_URL', 'http://localhost:8014').rstrip('/')
DAGU_HOME = os.environ.get('DAGU_HOME', '/home/brandon/projects/docker/dagu')
DAGU_TZ = ZoneInfo(os.environ.get('DAGU_TZ', 'America/Denver'))  # schedules fire in Dagu's tz

# Container mappings: service_id -> {container_name, compose_dir, service (compose service name)}
CONTAINERS = {
    # Media
    'immich': {'name': 'immich', 'service': 'immich', 'compose_dir': 'immich'},
    'jellyfin': {'name': 'jellyfin', 'service': 'jellyfin', 'compose_dir': 'jellyfin'},
    'audiobookshelf': {'name': 'audiobookshelf', 'service': 'audiobookshelf', 'compose_dir': 'audiobookshelf'},
    'romm': {'name': 'romm', 'service': 'romm', 'compose_dir': 'romm'},

    # Downloads
    'qbittorrent': {'name': 'qbittorrent', 'service': 'qbittorrent', 'compose_dir': 'torrents'},
    'jackett': {'name': 'jackett', 'service': 'jackett', 'compose_dir': 'jackett'},
    'ytdlp': {'name': 'yt-dlp-web', 'service': 'yt-dlp-web', 'compose_dir': 'youtube-downloader'},
    'deemix': {'name': 'deemix', 'service': 'deemix', 'compose_dir': 'deemix'},
    'gallery-dl': {'name': 'gallery-dl', 'service': 'gallery-dl', 'compose_dir': 'gallery-dl'},

    # Forge Apps
    'lifeforge': {'name': 'lifeforge_app', 'service': 'lifeforge', 'compose_dir': '/home/brandon/projects/LifeForge'},
    'artforge': {'name': 'artforge', 'service': 'artforge', 'compose_dir': '/home/brandon/projects/ArtForge'},
    'wordforge': {'name': 'wordforge', 'service': 'wordforge', 'compose_dir': '/home/brandon/projects/WordForge'},
    'mealforge': {'name': 'mealforge_app', 'service': 'mealforge', 'compose_dir': '/home/brandon/projects/MealForge'},
    'webforge': {'name': 'webforge_releases', 'service': 'webforge_releases', 'compose_dir': '/home/brandon/projects/WebForge'},
    'workforge': {'name': 'workforge_web', 'service': 'web', 'compose_dir': '/home/brandon/projects/WorkForge'},
    'wowforge': {'name': 'wowforge_app', 'service': 'wowforge', 'compose_dir': '/home/brandon/projects/WoWForge'},
    'homeforge': {'name': 'homeforge', 'service': 'homeforge', 'compose_dir': '/home/brandon/projects/HomeForge'},

    # Reading
    'greatreads-prod': {'name': 'greatreads_ereader', 'service': 'greatreads_ereader', 'compose_dir': '/home/brandon/projects/Ereader/greatreads', 'compose_file': 'docker-compose.ereader.yml'},
    'booknews': {'name': 'booknews', 'service': 'booknews', 'compose_dir': '/home/brandon/projects/NerdNews'},
    'funforge': {'name': 'funforge', 'service': 'funforge', 'compose_dir': '/home/brandon/projects/FunForge'},
    'calibre': {'name': 'calibre', 'service': 'calibre', 'compose_dir': 'calibre'},
    'libby-web': {'name': 'libby-web', 'service': 'libby-web', 'compose_dir': 'libby-web'},

    # Tools
    'office': {'name': 'agentbus_mattermost', 'service': 'mattermost', 'compose_dir': '/home/brandon/projects/agent-bus'},
    'stash': {'name': 'stash', 'service': 'stash', 'compose_dir': 'stash'},
    'trilium': {'name': 'trilium', 'service': 'trilium', 'compose_dir': 'trilium'},
    'vaultwarden': {'name': 'vaultwarden', 'service': 'vaultwarden', 'compose_dir': 'vaultwarden'},

    # Infrastructure
    'dagu': {'name': 'dagu', 'service': 'dagu', 'compose_dir': 'dagu'},
    'pihole': {'name': 'pihole', 'service': 'pihole', 'compose_dir': 'pihole'},
    'grafana': {'name': 'grafana', 'service': 'grafana', 'compose_dir': 'monitoring'},
    'prometheus': {'name': 'prometheus', 'service': 'prometheus', 'compose_dir': 'monitoring'},
    'alertmanager': {'name': 'alertmanager', 'service': 'alertmanager', 'compose_dir': 'monitoring'},
}

# =============================================================================
# Infrastructure Monitoring — runs in a background thread every 60 s,
# persists to SQLite, caches latest snapshot for fast API responses.
# =============================================================================

DB_PATH = '/app/data/metrics.db'

# Every container we want to track on the health page (actual docker name → display info)
MONITORED_CONTAINERS = [
    {'name': 'booknews',       'label': 'NerdNews',       'category': 'Apps'},
    {'name': 'greatreads_ereader', 'label': 'GreatReads',     'category': 'Apps'},
    {'name': 'audiobookshelf', 'label': 'Audiobookshelf', 'category': 'Apps'},
    {'name': 'calibre',        'label': 'Calibre',        'category': 'Apps'},
    {'name': 'libby-web',      'label': 'Libby Browser',  'category': 'Apps'},
    {'name': 'lifeforge_app',  'label': 'LifeForge',      'category': 'Apps'},
    {'name': 'artforge',       'label': 'ArtForge',       'category': 'Apps'},
    {'name': 'wordforge',      'label': 'WordForge',      'category': 'Apps'},
    {'name': 'funforge',       'label': 'FunForge',       'category': 'Apps'},
    {'name': 'workforge_web',  'label': 'WorkForge',      'category': 'Apps'},
    {'name': 'wowforge_app',   'label': 'WoWForge',       'category': 'Apps'},
    {'name': 'homeforge',      'label': 'HomeForge',      'category': 'Apps'},
    {'name': 'immich',         'label': 'Immich',         'category': 'Media'},
    {'name': 'immich-db',      'label': 'Immich DB',      'category': 'Media'},
    {'name': 'jellyfin',       'label': 'Jellyfin',       'category': 'Media'},
    {'name': 'romm',           'label': 'RomM',           'category': 'Media'},
    {'name': 'romm-db',        'label': 'RomM DB',        'category': 'Media'},
    {'name': 'qbittorrent',    'label': 'qBittorrent',    'category': 'Downloads'},
    {'name': 'jackett',        'label': 'Jackett',        'category': 'Downloads'},
    {'name': 'flaresolverr',   'label': 'FlareSolverr',   'category': 'Downloads'},
    {'name': 'yt-dlp-web',     'label': 'YT-DLP',         'category': 'Downloads'},
    {'name': 'deemix',         'label': 'Deemix',         'category': 'Downloads'},
    {'name': 'gallery-dl',     'label': 'Gallery-DL',     'category': 'Downloads'},
    {'name': 'agentbus_mattermost', 'label': 'Office (Mattermost)', 'category': 'Tools'},
    {'name': 'agentbus_postgres',   'label': 'Office DB',          'category': 'Tools'},
    {'name': 'trilium',        'label': 'Trilium',        'category': 'Tools'},
    {'name': 'stash',          'label': 'Stash',          'category': 'Tools'},
    {'name': 'vaultwarden',    'label': 'Vaultwarden',    'category': 'Tools'},
    {'name': 'fileshare-miniserve',   'label': 'Fileshare (serve)',  'category': 'Tools', 'optional': True},
    {'name': 'fileshare-cloudflared', 'label': 'Fileshare (tunnel)', 'category': 'Tools', 'optional': True},
    {'name': 'dagu',           'label': 'Dagu',           'category': 'Infrastructure'},
    {'name': 'pihole',         'label': 'Pi-hole',        'category': 'Infrastructure'},
    {'name': 'mullvad-vpn',    'label': 'Mullvad VPN',    'category': 'Infrastructure'},
    {'name': 'grafana',        'label': 'Grafana',        'category': 'Infrastructure'},
    {'name': 'prometheus',     'label': 'Prometheus',     'category': 'Infrastructure'},
    {'name': 'alertmanager',   'label': 'Alertmanager',   'category': 'Infrastructure'},
    {'name': 'cadvisor',       'label': 'cAdvisor',       'category': 'Infrastructure'},
    {'name': 'node-exporter',  'label': 'node_exporter',  'category': 'Infrastructure'},
    {'name': 'dashboard',      'label': 'Dashboard',      'category': 'Infrastructure'},
]

THRESHOLDS = {
    'cpu':         {'warn': 85, 'crit': 95},
    'ram':         {'warn': 85, 'crit': 95},
    # Swap is graded on memory pressure (PSI 'some' avg60, %), not fill (#70): full swap with
    # nothing paging in is just cold pages parked on disk.
    'swap':        {'warn': 10, 'crit': 25},
    'docker_disk': {'warn': 75, 'crit': 85},
    'ssd250_disk': {'warn': 85, 'crit': 93},
    'nas_disk':    {'warn': 85, 'crit': 93},
    'external_disk': {'warn': 85, 'crit': 93},
    'nvme_disk': {'warn': 85, 'crit': 93},
    'allston_disk': {'warn': 85, 'crit': 93},
    'flash_disk': {'warn': 90, 'crit': 98},
    'pve01_root_disk':     {'warn': 85, 'crit': 93},
    'pve01_fenway_disk':   {'warn': 85, 'crit': 93},
    'pve01_brighton_disk': {'warn': 85, 'crit': 93},
    'pve01_beacon_disk':   {'warn': 85, 'crit': 93},
}

PROMETHEUS_URL = os.environ.get('PROMETHEUS_URL', 'http://127.0.0.1:9090')

# pve01, the backup server (#57). Read from its node_exporter through Prometheus.
PVE01_DRIVE_LAYOUT = [
    {'id': 'pve01_root_disk', 'name': 'pve01 root', 'device': 'sda', 'disks': ['sda'],
     'category': 'pve01', 'mountpoint': '/', 'size_gb_hint': 101, 'purpose': 'pve01 OS (LV on the SSD)'},
    {'id': 'pve01_fenway_disk', 'name': 'fenway', 'device': 'sda', 'disks': ['sda'],
     'category': 'pve01', 'mountpoint': '/mnt/fenway', 'size_gb_hint': 316,
     'purpose': 'Proxmox Backup Server datastore (thin LV on the SSD)'},
    {'id': 'pve01_brighton_disk', 'name': 'brighton', 'device': 'sdb', 'disks': ['sdb'],
     'category': 'pve01', 'mountpoint': '/mnt/brighton', 'size_gb_hint': 2000,
     'purpose': 'Pictures and videos copy (rsync)'},
    {'id': 'pve01_beacon_disk', 'name': 'beacon', 'device': 'md0', 'disks': ['sdc', 'sdd'], 'raid': 'md0',
     'category': 'pve01', 'mountpoint': '/mnt/beacon', 'size_gb_hint': 320,
     'purpose': 'Documents restic repo (RAID1, sdc + sdd)'},
]

DRIVE_LAYOUT = [
    {
        'id': 'nvme_disk',
        'name': 'nvme',
        'device': 'nvme0n1',
        'category': 'internal',
        'mountpoint': '/',
        'size_gb_hint': 233,
        'purpose': 'Proxmox OS, VM disks, swap',
    },
    {
        'id': 'nas_disk',
        'name': 'boston',
        'device': 'sda',
        'category': 'internal',
        'mountpoint': '/mnt/boston',
        'size_gb_hint': 7300,
        'purpose': 'VM backups, bulk storage',
    },
    {
        'id': 'ssd250_disk',
        'name': 'ssd250',
        'device': 'sdb',
        'category': 'internal',
        'mountpoint': '/mnt/ssd250',
        'size_gb_hint': 224,
        'purpose': 'Extra VM storage',
    },
    {
        'id': 'allston_disk',
        'name': 'allston',
        'device': 'sdd',
        'category': 'external',
        'mountpoint': '/mnt/allston',
        'size_gb_hint': 1800,
        'purpose': 'Proxmox ISO/image storage (currently unplugged)',
        'transient': True,
    },
    {
        'id': 'external_disk',
        'name': 'external',
        'device': 'sdf',
        'category': 'external',
        'mountpoint': '/mnt/external',
        'size_gb_hint': 1800,
        'purpose': 'Personal files and media (currently unplugged)',
        'transient': True,
    },
    {
        'id': 'flash_disk',
        'name': 'flash drive',
        'device': 'sde',
        'category': 'external',
        'mountpoint': '/mnt/flash',
        'size_gb_hint': 14,
        'purpose': 'Temporary portable storage (ext4, label: flash-drive)',
        'transient': True,
    },
]

PROJECTS_ROOT = '/home/brandon/projects'

AUTOMATION_CONTAINERS = [
    'dashboard', 'libby-web', 'mullvad-vpn', 'dagu'
]

# The one record of what is backed up, where and why (docker#43). Read-only mount.
BACKUP_INVENTORY = os.environ.get('BACKUP_INVENTORY', '/home/brandon/projects/docker/docs/backup-inventory.yaml')

_latest_status: dict = {}
_status_lock = threading.Lock()
_latest_extended: dict = {}
_extended_lock = threading.Lock()


def _build_proxmox_ssh_base(user_env: str = 'PROXMOX_SSH_USER',
                            password_env: str = 'PROXMOX_SSH_PASSWORD',
                            default_user: str = 'brandon') -> tuple[list[str] | None, str | None]:
    """Build SSH command prefix from environment variables."""
    host = os.environ.get('PROXMOX_SSH_HOST', '').strip()
    user = os.environ.get(user_env, default_user).strip()
    password = os.environ.get(password_env, '').strip()
    if password.startswith(('"', "'")) and password.endswith(('"', "'")) and len(password) >= 2:
        password = password[1:-1]
    password = password.replace('\\#', '#')

    if not host:
        return None, 'PROXMOX_SSH_HOST not configured'

    use_password = bool(password and shutil.which('sshpass'))
    ssh_base = [
        'ssh',
        '-o', f'BatchMode={"no" if use_password else "yes"}',
        '-o', 'PreferredAuthentications=password,publickey',
        '-o', 'ConnectTimeout=6',
        '-o', 'StrictHostKeyChecking=no',
        '-o', 'UserKnownHostsFile=/dev/null',
        f'{user}@{host}',
    ]
    if use_password:
        ssh_base = ['sshpass', '-p', password] + ssh_base
    return ssh_base, None


def _init_db():
    os.makedirs('/app/data', exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.executescript('''
        CREATE TABLE IF NOT EXISTS metrics (
            ts              INTEGER PRIMARY KEY,
            cpu_pct         REAL,
            ram_used_mb     INTEGER,
            ram_total_mb    INTEGER,
            swap_used_mb    INTEGER,
            swap_total_mb   INTEGER,
            docker_disk_pct INTEGER,
            nas_disk_pct    INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_m_ts ON metrics(ts);
        CREATE TABLE IF NOT EXISTS container_events (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            ts              INTEGER,
            container_name  TEXT,
            status          TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_ce_ts  ON container_events(ts);
        CREATE INDEX IF NOT EXISTS idx_ce_con ON container_events(container_name, ts);
    ''')
    con.commit()
    con.close()


def _read_cpu() -> dict:
    """Host CPU % from /proc/stat sampled twice 1 s apart: busy work, and niced work separately.
    Niced work (Jellyfin thumbnails, whisper) yields to everything else, so severity uses `pct`,
    which leaves it out, the same as Prometheus HostCPUSaturated (#47)."""
    def _stat():
        with open('/proc/stat') as f:
            v = list(map(int, f.readline().split()[1:]))
        return v[1], v[3] + v[4], sum(v)   # (nice, idle+iowait, total)
    n1, i1, t1 = _stat()
    time.sleep(1)
    n2, i2, t2 = _stat()
    dt = t2 - t1
    if not dt:
        return {'pct': 0.0, 'niced_pct': 0.0}
    niced = (n2 - n1) / dt * 100
    return {'pct': round(max(0.0, 100 - (i2 - i1) / dt * 100 - niced), 1), 'niced_pct': round(niced, 1)}


def _read_mem() -> dict:
    """Parse /proc/meminfo for RAM and swap figures."""
    kv: dict = {}
    with open('/proc/meminfo') as f:
        for line in f:
            k, v = line.split(':')
            kv[k.strip()] = int(v.split()[0])   # values in kB
    return {
        'ram_used_mb':  (kv['MemTotal'] - kv['MemAvailable']) // 1024,
        'ram_total_mb':  kv['MemTotal']  // 1024,
        'swap_used_mb':  (kv['SwapTotal'] - kv['SwapFree']) // 1024,
        'swap_total_mb': kv['SwapTotal'] // 1024,
    }


def _read_mem_pressure() -> float | None:
    """PSI 'some avg60' for memory: % of the last minute tasks stalled waiting on memory."""
    try:
        with open('/proc/pressure/memory') as f:
            for line in f:
                if line.startswith('some '):
                    return float(line.split('avg60=')[1].split()[0])
    except (OSError, IndexError, ValueError):
        pass
    return None


def _read_disk(path: str) -> dict:
    try:
        st = os.statvfs(path)
        total = st.f_blocks * st.f_frsize
        avail = st.f_bavail * st.f_frsize
        used  = total - avail
        pct   = int(used / total * 100) if total else 0
        return {'used_gb': round(used / 1e9, 1), 'total_gb': round(total / 1e9, 1), 'pct': pct}
    except Exception:
        return {'used_gb': 0, 'total_gb': 0, 'pct': 0}


def _read_proxmox_disks_remote() -> dict[str, dict]:
    """Read selected Proxmox mount usage over SSH as a fallback for host-mismatch setups."""
    ssh_base, err = _build_proxmox_ssh_base()
    if not ssh_base or err:
        return {}

    code, out, _ = _run_cmd(
        ssh_base + [
            "df -B1 --output=target,size,used,pcent /mnt/external /mnt/ssd250 2>/dev/null | tail -n +2"
        ],
        timeout=12,
    )
    if code != 0 or not out:
        return {}

    mapping = {
        '/mnt/external': 'external_disk',
        '/mnt/ssd250': 'ssd250_disk',
    }
    result: dict[str, dict] = {}
    for ln in out.splitlines():
        parts = ln.split()
        if len(parts) < 4:
            continue
        target, size_b, used_b, pct_s = parts[:4]
        key = mapping.get(target)
        if not key:
            continue
        try:
            size = int(size_b)
            used = int(used_b)
            pct = int(str(pct_s).rstrip('%'))
        except Exception:
            continue
        result[key] = {
            'used_gb': round(used / 1e9, 1),
            'total_gb': round(size / 1e9, 1),
            'pct': pct,
        }
    return result


def _read_drive_inventory_remote() -> list[dict]:
    """Return full 7-drive inventory with mount status and usage from Proxmox when available."""
    ssh_base, _ = _build_proxmox_ssh_base()
    if not ssh_base:
        out = []
        for d in DRIVE_LAYOUT:
            out.append({
                **d,
                'mounted': False if d.get('mountpoint') else None,
                'used_gb': 0,
                'total_gb': d.get('size_gb_hint', 0),
                'pct': 0,
                'severity': 'warn',
                'source': 'hint',
            })
        return out

    df_cmd = "df -B1 --output=target,size,used,pcent / /mnt/boston /mnt/external /mnt/ssd250 /mnt/allston /mnt/flash 2>/dev/null | tail -n +2"
    c_df, out_df, _ = _run_cmd(ssh_base + [df_cmd], timeout=12)
    by_mount: dict[str, dict] = {}
    if c_df == 0 and out_df:
        for ln in out_df.splitlines():
            p = ln.split()
            if len(p) < 4:
                continue
            try:
                target = p[0]
                size = int(p[1])
                used = int(p[2])
                pct = int(p[3].rstrip('%'))
            except Exception:
                continue
            by_mount[target] = {
                'used_gb': round(used / 1e9, 1),
                'total_gb': round(size / 1e9, 1),
                'pct': pct,
            }

    lsblk_cmd = "lsblk -b -P -o NAME,SIZE,TYPE,MOUNTPOINT,RM,MODEL 2>/dev/null"
    c_lb, out_lb, _ = _run_cmd(ssh_base + [lsblk_cmd], timeout=12)
    by_device: dict[str, dict] = {}
    if c_lb == 0 and out_lb:
        for ln in out_lb.splitlines():
            kv = dict(re.findall(r'(\w+)="([^"]*)"', ln))
            name = kv.get('NAME')
            typ = kv.get('TYPE')
            if not name or typ != 'disk':
                continue
            try:
                size = int(kv.get('SIZE', '0'))
            except Exception:
                size = 0
            by_device[name] = {
                'size_gb': round(size / 1e9, 1),
                'model': kv.get('MODEL') or None,
                'rm': kv.get('RM') == '1',
            }

    out: list[dict] = []
    for d in DRIVE_LAYOUT:
        mount = d.get('mountpoint')
        m = by_mount.get(mount) if mount else None
        dev = by_device.get(d['device'])
        total_gb = (m or {}).get('total_gb', dev.get('size_gb') if dev else d.get('size_gb_hint', 0))
        used_gb = (m or {}).get('used_gb', 0)
        pct = (m or {}).get('pct', 0)

        if m:
            sev = _sev(pct, d['id']) if d['id'] in THRESHOLDS else ('crit' if pct >= 93 else 'warn' if pct >= 85 else 'ok')
            mounted = True
            source = 'df'
        else:
            mounted = False if mount else None
            if d.get('transient'):
                sev = 'ok'
                source = 'lsblk' if dev else 'hint'
            elif dev:
                sev = 'warn' if mount else 'ok'
                source = 'lsblk'
            else:
                sev = 'warn'
                source = 'hint'

        out.append({
            **d,
            'model': (dev or {}).get('model'),
            'removable': (dev or {}).get('rm'),
            'mounted': mounted,
            'used_gb': used_gb,
            'total_gb': total_gb,
            'pct': pct,
            'severity': sev,
            'source': source,
        })
    return out


def _prom_query(query: str) -> list[dict]:
    """Instant query against Prometheus; raises on any failure."""
    r = requests.get(f'{PROMETHEUS_URL}/api/v1/query', params={'query': query}, timeout=5)
    r.raise_for_status()
    return r.json()['data']['result']


def _read_pve01_drives() -> list[dict]:
    """pve01's drives from its node_exporter, via Prometheus (#57). No SSH into pve01 needed."""
    sel = '{instance="pve01",job="node"}'
    try:
        size  = {m['metric']['mountpoint']: float(m['value'][1]) for m in _prom_query(f'node_filesystem_size_bytes{sel}')}
        free  = {m['metric']['mountpoint']: float(m['value'][1]) for m in _prom_query(f'node_filesystem_free_bytes{sel}')}
        avail = {m['metric']['mountpoint']: float(m['value'][1]) for m in _prom_query(f'node_filesystem_avail_bytes{sel}')}
        disks = {m['metric']['device']: m['metric'] for m in _prom_query(f'node_disk_info{sel}')}
        md    = {(m['metric']['device'], m['metric']['state']): float(m['value'][1])
                 for m in _prom_query(f'node_md_disks{sel}')}
        error = None
    except Exception as ex:
        size, free, avail, disks, md, error = {}, {}, {}, {}, {}, str(ex)

    out: list[dict] = []
    for d in PVE01_DRIVE_LAYOUT:
        mount = d['mountpoint']
        model = ' + '.join(disks[x]['model'].replace('_', ' ') for x in d['disks']
                           if disks.get(x, {}).get('model')) or None
        entry = {**d, 'model': model, 'mounted': None, 'used_gb': 0,
                 'total_gb': d['size_gb_hint'], 'pct': 0, 'severity': 'warn', 'source': 'hint'}
        if error:
            entry['note'] = f'Prometheus unreachable: {error}'
        elif mount in size:
            used = size[mount] - free.get(mount, 0)
            denom = used + avail.get(mount, 0)
            pct = int(-(-used * 100 // denom)) if denom else 0   # rounds up, like df
            entry.update(mounted=True, used_gb=round(used / 1e9, 1), total_gb=round(size[mount] / 1e9, 1),
                         pct=pct, severity=_sev(pct, d['id']), source='prometheus')
        else:
            # The exporter lists every mounted filesystem it is allowed to see, so absent = not mounted.
            entry.update(mounted=False, note='Not reported by pve01 node_exporter')
        if d.get('raid'):
            failed = md.get((d['raid'], 'failed'), 0)
            active = md.get((d['raid'], 'active'), 0)
            entry['raid_active'] = int(active)
            if failed or (md and active < len(d['disks'])):
                entry['severity'] = 'crit'
                entry['note'] = f'RAID {d["raid"]} degraded: {int(active)} of {len(d["disks"])} disks active'
        out.append(entry)
    if error:
        # One unreachable Prometheus is one problem, not four.
        for e in out[1:]:
            e['severity'] = 'ok'
    return out


def _read_containers() -> list:
    """Get status of every monitored container in a single docker ps call."""
    try:
        r = subprocess.run(
            ['docker', 'ps', '-a', '--format', '{{.Names}}|{{.Status}}'],
            capture_output=True, text=True, timeout=15)
        live = {}
        for line in r.stdout.strip().splitlines():
            if '|' in line:
                n, s = line.split('|', 1)
                live[n.strip()] = s.strip()
    except Exception:
        live = {}

    out = []
    for c in MONITORED_CONTAINERS:
        raw = live.get(c['name'], '')
        if not raw:
            if c.get('optional'):
                state, health = 'idle', None
            else:
                state, health = 'missing', None
        elif raw.lower().startswith('up'):
            state = 'running'
            health = ('unhealthy' if '(unhealthy)' in raw else
                      'healthy'   if '(healthy)'   in raw else
                      'starting'  if '(starting)'  in raw else None)
        else:
            if c.get('optional'):
                state, health = 'idle', None
            else:
                state, health = 'stopped', None
        out.append({**c, 'state': state, 'health': health, 'raw_status': raw})
    return out


def _sev(value: float, key: str) -> str:
    t = THRESHOLDS.get(key, {})
    return ('crit' if value >= t.get('crit', 101) else
            'warn' if value >= t.get('warn', 101) else 'ok')


def _read_container_stats() -> list:
    """Per-container CPU % and memory usage via a single docker stats call."""
    try:
        r = subprocess.run(
            ['docker', 'stats', '--no-stream', '--format',
             '{{.Name}},{{.CPUPerc}},{{.MemUsage}},{{.MemPerc}}'],
            capture_output=True, text=True, timeout=30)
        out = []
        for line in r.stdout.strip().splitlines():
            parts = line.split(',', 3)
            if len(parts) < 4:
                continue
            name, cpu_s, mem_s, memp_s = parts
            try:
                cpu_pct  = float(cpu_s.strip().rstrip('%') or 0)
                mem_pct  = float(memp_s.strip().rstrip('%') or 0)
                mem_used = mem_s.split('/')[0].strip()
            except ValueError:
                continue
            out.append({'name': name.strip(), 'cpu_pct': round(cpu_pct, 2),
                        'mem_pct': round(mem_pct, 2), 'mem_used': mem_used})
        # Sort by CPU descending so the frontend can just slice [:N]
        out.sort(key=lambda x: x['cpu_pct'], reverse=True)
        return out
    except Exception as ex:
        logger.warning(f'docker stats error: {ex}')
        return []


def _run_cmd(cmd: list, timeout: int = 15, cwd: str | None = None) -> tuple[int, str, str]:
    """Run a command and return (exit_code, stdout, stderr) without raising."""
    try:
        res = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return res.returncode, (res.stdout or '').strip(), (res.stderr or '').strip()
    except Exception as ex:
        return 1, '', str(ex)


def _repo_status(repo: dict) -> dict:
    name = repo['name']
    path = repo['path']

    def git(args: list[str]) -> tuple[int, str, str]:
        return _run_cmd(['git', '-c', f'safe.directory={path}', '-C', path] + args)

    if not os.path.isdir(path):
        return {
            'name': name,
            'path': path,
            'severity': 'crit',
            'state': 'missing',
            'branch': None,
            'dirty_files': 0,
            'conflicts': 0,
            'summary': 'Repository path not found',
        }

    code, out, err = git(['rev-parse', '--is-inside-work-tree'])
    if code != 0 or out.lower() != 'true':
        if 'dubious ownership' in (err or '').lower():
            return {
                'name': name,
                'path': path,
                'severity': 'warn',
                'state': 'safe_directory_required',
                'branch': None,
                'dirty_files': 0,
                'conflicts': 0,
                'summary': 'Git safe.directory ownership check blocked this repo',
            }
        return {
            'name': name,
            'path': path,
            'severity': 'crit',
            'state': 'not_git',
            'branch': None,
            'dirty_files': 0,
            'conflicts': 0,
            'summary': 'Not a git repository',
        }

    _, branch, _ = git(['branch', '--show-current'])
    _, porcelain, _ = git(['status', '--porcelain'])

    lines = [ln for ln in porcelain.splitlines() if ln.strip()]
    conflict_prefixes = {'UU', 'AA', 'DD', 'AU', 'UA', 'DU', 'UD'}
    conflicts = 0
    for ln in lines:
        p = ln[:2].strip()
        if p in conflict_prefixes:
            conflicts += 1

    dirty_files = len(lines)
    dirty_non_conflict = max(dirty_files - conflicts, 0)

    upstream = None
    ahead = 0
    behind = 0
    up_code, up_out, _ = git(['rev-parse', '--abbrev-ref', '--symbolic-full-name', '@{upstream}'])
    if up_code == 0 and up_out:
        upstream = up_out
        lr_code, lr_out, _ = git(['rev-list', '--left-right', '--count', '@{upstream}...HEAD'])
        if lr_code == 0 and lr_out:
            try:
                left, right = lr_out.split()
                behind = int(left)
                ahead = int(right)
            except Exception:
                ahead, behind = 0, 0

    if conflicts > 0:
        severity = 'crit'
        state = 'merge_conflict'
        summary = f'{conflicts} merge conflict file(s)'
    elif dirty_non_conflict > 0:
        severity = 'warn'
        state = 'dirty'
        summary = f'{dirty_non_conflict} uncommitted change(s)'
    elif behind > 0 and ahead > 0:
        severity = 'warn'
        state = 'diverged'
        summary = f'Diverged from upstream (+{ahead}/-{behind})'
    elif behind > 0:
        severity = 'warn'
        state = 'behind'
        summary = f'Behind upstream by {behind} commit(s)'
    elif ahead > 0:
        severity = 'warn'
        state = 'ahead'
        summary = f'Ahead of upstream by {ahead} commit(s)'
    elif upstream is None:
        severity = 'warn'
        state = 'no_upstream'
        summary = 'No upstream tracking branch configured'
    else:
        severity = 'ok'
        state = 'clean'
        summary = 'Clean and up to date with upstream refs'

    return {
        'name': name,
        'path': path,
        'severity': severity,
        'state': state,
        'branch': branch or None,
        'upstream': upstream,
        'dirty_files': dirty_files,
        'conflicts': conflicts,
        'summary': summary,
    }


def _discover_repo_targets() -> list[dict]:
    repos: list[dict] = []
    try:
        if not os.path.isdir(PROJECTS_ROOT):
            return repos
        for entry in os.scandir(PROJECTS_ROOT):
            if not entry.is_dir(follow_symlinks=False):
                continue
            if os.path.isdir(os.path.join(entry.path, '.git')):
                repos.append({'name': entry.name, 'path': entry.path})
    except Exception:
        return repos
    repos.sort(key=lambda r: r['name'].lower())
    return repos


DEPLOY_STATE_FILE = '/home/brandon/projects/docker/logs/deploy/state.json'
DEPLOY_STATE_STALE_S = 15 * 60  # reconciler runs every ~2 min (docker#45)


def _read_deploy_state() -> tuple[dict, str | None]:
    """Per-repo results from the GitOps reconciler (agent-bus threads/016), plus a staleness note."""
    try:
        with open(DEPLOY_STATE_FILE) as f:
            state = json.load(f)
    except FileNotFoundError:
        return {}, None
    except Exception as ex:
        return {}, f'deploy state unreadable: {ex}'
    note = None
    try:
        updated = datetime.fromisoformat(state.get('updated'))
        age = time.time() - updated.timestamp()
        if age > DEPLOY_STATE_STALE_S:
            note = f'reconciler last ran {int(age // 60)} min ago'
    except Exception:
        note = 'deploy state has no valid "updated" time'
    return state.get('repos') or {}, note


def _deploy_status(repo: dict, entry: dict | None, stale_note: str | None) -> dict:
    """Deploy column for one repo: deployed sha vs origin/main and the last result."""
    has_script = os.path.isfile(os.path.join(repo['path'], 'deploy'))
    if not entry:
        return {'severity': 'none', 'state': 'manual' if not has_script else 'not enrolled',
                'has_script': has_script}
    status = entry.get('status') or 'unknown'
    deployed, origin = entry.get('deployed_sha'), entry.get('origin_sha')
    if status == 'failed':
        sev, state = 'crit', 'failed'
    elif status == 'deploying':
        sev, state = 'warn', 'deploying'
    elif status.startswith('skipped'):
        sev, state = 'warn', status.replace('-', ' ')
    elif deployed and origin and deployed != origin:
        sev, state = 'warn', 'out of sync'
    elif status == 'ok':
        sev, state = 'ok', 'in sync'
    else:
        sev, state = 'warn', status
    if stale_note and sev == 'ok':
        sev = 'warn'
    return {
        'severity': sev, 'state': state, 'has_script': has_script,
        'deployed_sha': deployed, 'origin_sha': origin, 'ts': entry.get('ts'),
        'message': entry.get('message'), 'log': entry.get('log'),
        'rollback_tag': entry.get('rollback_tag'), 'stale': stale_note,
    }


def _read_git_repos() -> dict:
    targets = _discover_repo_targets()
    repos = [_repo_status(r) for r in targets]
    deploy_state, stale_note = _read_deploy_state()
    by_path = {e.get('path'): e for e in deploy_state.values() if isinstance(e, dict)}
    for r in repos:
        entry = deploy_state.get(r['name']) or by_path.get(r['path'])
        r['deploy'] = _deploy_status(r, entry, stale_note)
        # A failed or drifting deploy means prod is not running main: at least a warning.
        if r['deploy']['severity'] in ('warn', 'crit') and r['severity'] == 'ok':
            r['severity'] = 'warn'
    worst = 'ok'
    if any(r['severity'] == 'crit' for r in repos):
        worst = 'crit'
    elif any(r['severity'] == 'warn' for r in repos):
        worst = 'warn'
    return {
        'severity': worst,
        'repos': repos,
    }


def _parse_cron_line(line: str) -> tuple[str, str] | None:
    s = line.strip()
    if not s or s.startswith('#'):
        return None
    parts = s.split()
    if len(parts) < 6:
        return None
    schedule = ' '.join(parts[:5])
    command = ' '.join(parts[5:])
    return schedule, command


def _extract_log_time(log_line: str) -> str | None:
    # Supports ISO-leading log lines and syslog-style month/day lines.
    m = re.match(r'^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[+-]\d{2}:\d{2}|Z)?)', log_line)
    if m:
        return m.group(1)
    m = re.match(r'^([A-Z][a-z]{2}\s+\d+\s+\d{2}:\d{2}:\d{2})', log_line)
    if m:
        return m.group(1)
    return None


def _find_last_cron_run(command: str) -> dict | None:
    """Best-effort lookup in syslog/cron logs for the command basename."""
    cmd_token = command.strip().split()[0] if command.strip() else ''
    base = os.path.basename(cmd_token)
    if not base:
        return None

    log_candidates = [
        '/host_var_log/syslog', '/host_var_log/cron.log',
        '/var/log/syslog', '/var/log/cron.log',
    ]
    for log_path in log_candidates:
        if not os.path.exists(log_path):
            continue
        code, out, _ = _run_cmd([
            'sh', '-c',
            f"tail -n 8000 {log_path} | grep -i 'CRON' | grep -F '{base}' | tail -n 1"
        ], timeout=8)
        if code == 0 and out:
            return {
                'line': out,
                'time': _extract_log_time(out),
                'log_path': log_path,
            }
    return None


def _read_backup_log_status_local(script_name: str) -> dict | None:
    """Best-effort status from local backup log files."""
    patterns = {
        'backup-script.sh': os.path.expanduser('~/.local/state/backups/backup-20*.log'),
        'backup-external.sh': os.path.expanduser('~/.local/state/backups/backup-external-*.log'),
    }
    pattern = patterns.get(script_name)
    if not pattern:
        return None

    files = sorted(glob.glob(pattern), key=os.path.getmtime, reverse=True)
    if not files:
        return None

    latest = files[0]
    try:
        with open(latest, 'r', errors='replace') as f:
            tail = f.readlines()[-120:]
        content = ''.join(tail)
        completed = 'completed at' in content.lower()
        skipped = 'skipping external backup' in content.lower()
        failed = 'FAILED' in content
        mtime = datetime.fromtimestamp(os.path.getmtime(latest)).isoformat(timespec='seconds')
        if failed:
            severity, note = 'crit', 'Backup log reports one or more failed sections.'
        elif skipped:
            severity, note = 'warn', 'External backup was skipped because drive was not mounted.'
        elif completed:
            severity, note = 'ok', 'Backup completed successfully.'
        else:
            severity, note = 'warn', 'Backup log found but completion status is unclear.'
        return {
            'time': mtime,
            'log_path': latest,
            'severity': severity,
            'status_note': note,
        }
    except Exception:
        return None


def _cron_description(command: str) -> str:
    c = command.lower()
    if '>> /home/brandon/projects/docker/backup.log 2>&1' in c:
        return 'Docker Log Backups'
    if '>> /home/brandon/backups/immich-daily/cron.log 2>&1' in c:
        return 'Immich Log Backups'
    if '/home/brandon/projects/docker/immich/watchdog.sh' in c:
        return 'Immich Watchdog'
    if 'backup-script.sh' in c:
        return 'Hourly backup to internal backup storage (documents/media/dockerhost).'
    if 'backup-external.sh' in c:
        return 'Hourly backup to external drive when connected (pictures/videos).'
    if 'run-parts --report /etc/cron.hourly' in c:
        return 'Runs all hourly system maintenance jobs.'
    if 'run-parts --report /etc/cron.daily' in c:
        return 'Runs all daily system maintenance jobs.'
    if 'run-parts --report /etc/cron.weekly' in c:
        return 'Runs all weekly system maintenance jobs.'
    if 'run-parts --report /etc/cron.monthly' in c:
        return 'Runs all monthly system maintenance jobs.'
    if 'docker' in c and 'compose' in c:
        return 'Docker automation task.'
    if '/home/brandon/projects/' in c:
        try:
            script = os.path.basename(command.split()[0])
            return f'Runs script: {script}'
        except Exception:
            pass
    return 'Scheduled task.'


def _cron_schedule_human(schedule: str) -> str:
    parts = schedule.split()
    if len(parts) != 5:
        return f'Custom schedule ({schedule})'
    minute, hour, dom, month, dow = parts
    if schedule == '* * * * *':
        return 'Every minute'
    if minute.startswith('*/') and minute[2:].isdigit() and hour == '*' and dom == '*' and month == '*' and dow == '*':
        return f'Every {int(minute[2:])} minutes'
    if hour.startswith('*/') and hour[2:].isdigit() and dom == '*' and month == '*' and dow == '*' and minute.isdigit():
        return f'Every {int(hour[2:])} hours at minute {int(minute):02d}'
    if hour == '*' and dom == '*' and month == '*' and dow == '*' and minute.isdigit():
        return f'Hourly at minute {int(minute):02d}'
    if dom == '*' and month == '*' and dow == '*' and hour.isdigit() and minute.isdigit():
        return f'Daily at {int(hour):02d}:{int(minute):02d}'
    if dom == '*' and month == '*' and dow in {'0', '7', '1', '2', '3', '4', '5', '6'} and hour.isdigit() and minute.isdigit():
        days = {'0': 'Sunday', '7': 'Sunday', '1': 'Monday', '2': 'Tuesday', '3': 'Wednesday', '4': 'Thursday', '5': 'Friday', '6': 'Saturday'}
        return f"Weekly on {days[dow]} at {int(hour):02d}:{int(minute):02d}"
    if dom.isdigit() and month == '*' and dow == '*' and hour.isdigit() and minute.isdigit():
        return f'Monthly on day {int(dom)} at {int(hour):02d}:{int(minute):02d}'
    return f'Custom cron ({schedule})'


def _cron_next_run(schedule: str) -> str | None:
    try:
        nxt = croniter(schedule, datetime.now()).get_next(datetime)
        return nxt.isoformat(timespec='seconds')
    except Exception:
        return None


def _is_noisy_noop_cron(command: str) -> bool:
    c = (command or '').strip().lower()
    if '/dev/null' not in c:
        return False
    if c in ('>/dev/null 2>&1', '> /dev/null 2>&1', '>>/dev/null 2>&1', '>> /dev/null 2>&1'):
        return True
    if c.startswith('command -v ') and '> /dev/null &&' in c:
        return True
    noisy_prefixes = (
        'test -x /usr/sbin/anacron',
        '[ -x /usr/lib/php/sessionclean ]',
    )
    if c.startswith(noisy_prefixes):
        return True
    if 'run-parts --report /etc/cron.' in c:
        return True
    return False


def _normalized_cron_entry(source: str, schedule: str, command: str) -> dict | None:
    if _is_noisy_noop_cron(command):
        return None
    cmd_token = command.split()[0] if command else ''
    script_exists = bool(cmd_token and cmd_token.startswith('/') and os.path.exists(cmd_token))
    sev = 'ok' if (not cmd_token.startswith('/') or script_exists) else 'crit'
    cmd_base = os.path.basename((command.strip().split()[0] if command.strip() else ''))
    last = _find_last_cron_run(command) or {}
    if not last and cmd_base in ('backup-script.sh', 'backup-external.sh'):
        last = _read_backup_log_status_local(cmd_base) or {}

    status_note = last.get('status_note')
    if last.get('time') is None and sev != 'crit':
        sev = 'warn'
    return {
        'source': source,
        'schedule': schedule,
        'schedule_human': _cron_schedule_human(schedule),
        'command': command,
        'description': _cron_description(command),
        'next_run': _cron_next_run(schedule),
        'script_exists': script_exists if cmd_token.startswith('/') else None,
        'last_seen': last.get('time'),
        'last_seen_raw': last.get('line'),
        'log_path': last.get('log_path'),
        'status_note': status_note,
        'severity': sev,
    }


def _read_backup_log_status_remote(ssh_base: list[str], script_name: str) -> dict | None:
    """Best-effort status from backup logs on the Proxmox host for brandon-run scripts."""
    patterns = {
        'backup-script.sh': 'backup-20*.log',
        'backup-external.sh': 'backup-external-*.log',
    }
    pattern = patterns.get(script_name)
    if not pattern:
        return None

    cmd = (
        "LOG_DIR=\"${HOME}/.local/state/backups\"; "
        f"LATEST=$(ls -1t \"$LOG_DIR\"/{pattern} 2>/dev/null | head -n 1); "
        "if [ -z \"$LATEST\" ]; then exit 3; fi; "
        "echo \"PATH:$LATEST\"; "
        "date -r \"$LATEST\" --iso-8601=seconds | sed 's/^/MTIME:/' ; "
        "tail -n 120 \"$LATEST\""
    )
    code, out, _ = _run_cmd(ssh_base + [cmd], timeout=12)
    if code != 0 or not out:
        return None

    log_path = None
    mtime = None
    for ln in out.splitlines():
        if ln.startswith('PATH:'):
            log_path = ln.split(':', 1)[1].strip()
        elif ln.startswith('MTIME:'):
            mtime = ln.split(':', 1)[1].strip()

    content = out
    completed = 'completed at' in content.lower()
    skipped = 'skipping external backup' in content.lower()
    failed = 'FAILED' in content
    if failed:
        severity, note = 'crit', 'Backup log reports one or more failed sections.'
    elif skipped:
        severity, note = 'warn', 'External backup was skipped because drive was not mounted.'
    elif completed:
        severity, note = 'ok', 'Backup completed successfully.'
    else:
        severity, note = 'warn', 'Backup log found but completion status is unclear.'

    return {
        'time': mtime,
        'log_path': log_path,
        'severity': severity,
        'status_note': note,
    }


def _read_vm_backup_overview() -> dict:
    """Best-effort Proxmox VM backup visibility."""
    root_base, _ = _build_proxmox_ssh_base('PROXMOX_ROOT_SSH_USER', 'PROXMOX_ROOT_SSH_PASSWORD', 'root')
    user_base, _ = _build_proxmox_ssh_base()
    ssh_candidates = [b for b in [root_base, user_base] if b]

    if not ssh_candidates:
        return {
            'id': 'proxmox_vm',
            'title': 'Proxmox backup job: boston_backups',
            'includes': [
                'Location: /mnt/boston/proxmox-backups',
                'Scope: VMs 101, 100, 102, 103',
                'Format: vzdump compressed VMA archive',
                'Retention: keep-weekly=3',
            ],
            'schedule': None,
            'next_run': None,
            'last_run': None,
            'running': False,
            'progress_pct': None,
            'sync_state': 'unknown',
            'severity': 'warn',
            'status_note': 'Proxmox SSH not configured for VM backup visibility.',
            'artifacts': [],
        }

    ssh_base = None
    files_cmd = "ls -1t /mnt/boston/proxmox-backups/dump/vzdump-* /mnt/boston/proxmox-backups/vzdump-* /var/lib/vz/dump/vzdump-* 2>/dev/null | head -n 24"
    code = 1
    out = ''
    for base in ssh_candidates:
        c, o, _ = _run_cmd(base + [files_cmd], timeout=12)
        if c == 0:
            code, out = c, o
            ssh_base = base
            break
    if ssh_base is None:
        ssh_base = ssh_candidates[0]

    artifacts = [ln.strip() for ln in out.splitlines() if ln.strip()] if code == 0 else []

    last_run = None
    if artifacts:
        c2, ts, _ = _run_cmd(ssh_base + [f"date -r '{artifacts[0]}' --iso-8601=seconds"], timeout=8)
        if c2 == 0 and ts:
            last_run = ts.strip()

    running = False
    c3, p_out, _ = _run_cmd(ssh_base + ["pgrep -af 'vzdump|proxmox-backup-client' | grep -v grep"], timeout=8)
    if c3 == 0 and p_out.strip():
        running = True

    schedule = None
    c4, s_out, _ = _run_cmd(ssh_base + ["awk '/^schedule[[:space:]]/{print; exit}' /etc/pve/vzdump.cron 2>/dev/null"], timeout=8)
    if c4 == 0 and s_out.strip():
        raw = s_out.strip()
        m = re.match(r'^schedule\s+([a-z]{3})\s+(\d{2}):(\d{2})$', raw)
        if m:
            dow, hh, mm = m.groups()
            days = {
                'sun': 'Sunday', 'mon': 'Monday', 'tue': 'Tuesday', 'wed': 'Wednesday',
                'thu': 'Thursday', 'fri': 'Friday', 'sat': 'Saturday',
            }
            schedule = f"Every {days.get(dow, dow)} at {hh}:{mm}"
        else:
            schedule = raw

    # If config parsing is unavailable from the current SSH user, fall back to known job cadence.
    if not schedule:
        schedule = 'Every Sunday at 03:00'

    next_run = _cron_next_run('0 3 * * 0')

    total_size = None
    c5, sz_out, _ = _run_cmd(ssh_base + ["du -sb /mnt/boston/proxmox-backups 2>/dev/null | awk '{print $1}'"], timeout=8)
    if c5 == 0 and sz_out.strip().isdigit():
        try:
            total_size = round(int(sz_out.strip()) / 1e9, 1)
        except Exception:
            total_size = None

    severity = 'ok' if artifacts else 'warn'
    if running:
        severity = 'warn'
    status_note = 'Detected VM backup archives.' if artifacts else 'No VM backup archives detected in expected paths.'
    if running:
        status_note = 'VM backup appears to be running now.'
    elif artifacts and total_size is not None:
        status_note = f'Detected VM backup archives (~{total_size} GB total).'

    return {
        'id': 'proxmox_vm',
        'title': 'Proxmox backup job: boston_backups',
        'includes': [
            'Location: /mnt/boston/proxmox-backups',
            'Scope: VMs 101, 100, 102, 103',
            'Format: vzdump compressed VMA archive',
            'Retention: keep-weekly=3',
            'VM 102 currently backs up EFI/TPM only (no main disk)',
        ],
        'schedule': schedule,
        'next_run': next_run,
        'last_run': last_run,
        'running': running,
        'progress_pct': 25 if running else None,
        'sync_state': 'matched' if artifacts else 'unknown',
        'severity': severity,
        'status_note': status_note,
        'artifacts': artifacts[:5],
    }


_COPY_KEYS = ('primary', 'secondary', 'tertiary', 'offsite')


def _backup_copy(raw, vm: dict | None, live_dags: set = frozenset()) -> dict:
    """Normalise one copy (primary/secondary/offsite) and attach its live status."""
    copy = dict(raw) if isinstance(raw, dict) else {'state': 'none' if raw in (None, 'none') else str(raw)}
    copy['state'] = str(copy.get('state') or 'none')
    copy['live'] = None
    dag = copy.get('dag')
    if dag:
        run = _dagu_latest_run(dag)
        if copy['state'] == 'planned':
            # A planned copy only gets live status once its DAG has run, so a job
            # that went live without an inventory update still shows up. A DAG that
            # is already live for another entry (proxmox-backup-rsync) proves nothing
            # about this one.
            if not run or dag in live_dags:
                return copy
            copy['inventory_stale'] = True
        if run:
            label, sev = _DAGU_STATUS.get(run.get('status'), ('unknown', 'warn'))
            started = _dagu_parse_time(run.get('startedAt'))
            copy['live'] = {
                'status': label,
                'severity': sev,
                'last_run': started.isoformat() if started else None,
                'url': f"{DAGU_URL}/dag-runs/{dag}/{run['dagRunId']}" if run.get('dagRunId') else f'{DAGU_URL}/dags/{dag}',
            }
        else:
            copy['live'] = {'status': 'no runs yet', 'severity': 'warn', 'last_run': None, 'url': f'{DAGU_URL}/dags/{dag}'}
    elif copy.get('method') == 'vzdump' and copy.get('scheduler') == 'proxmox' and vm:
        copy['live'] = {
            'status': vm.get('status_note') or '',
            'severity': vm.get('severity', 'warn'),
            'last_run': vm.get('last_run'),
            'url': None,
        }
    return copy


_BACKUP_DAG_NAME = re.compile(r'backup|restic|restore')


def _unlisted_backup_dags(inv: dict) -> list[dict]:
    """Backup DAGs (tagged `backup`, or named like one) that no inventory entry references."""
    import yaml
    listed = set()
    for e in inv.get('entries') or []:
        for k in (*_COPY_KEYS, 'restore_test'):
            if isinstance(e.get(k), dict) and e[k].get('dag'):
                listed.add(e[k]['dag'])
    listed.update(d['dag'] for d in inv.get('drives') or [] if isinstance(d, dict) and d.get('dag'))
    unlisted = []
    for path in sorted(glob.glob(os.path.join(DAGU_HOME, 'dags', '*.y*ml'))):
        try:
            with open(path) as f:
                spec = yaml.safe_load(f) or {}
        except Exception:
            continue
        name = spec.get('name') or os.path.splitext(os.path.basename(path))[0]
        tags = spec.get('tags') or []
        tags = [t.strip() for t in tags.split(',')] if isinstance(tags, str) else [str(t) for t in tags]
        if name in listed or not ('backup' in tags or _BACKUP_DAG_NAME.search(name)):
            continue
        run = _dagu_latest_run(name)
        label, sev = _DAGU_STATUS.get(run.get('status'), ('unknown', 'warn')) if run else ('no runs yet', 'warn')
        unlisted.append({
            'dag': name,
            'description': spec.get('description'),
            'schedule': spec.get('schedule'),
            'status': label,
            # Missing from the inventory is a warning; a failing run is still a failure.
            'severity': 'crit' if sev == 'crit' else 'warn',
            'url': f"{DAGU_URL}/dags/{os.path.splitext(os.path.basename(path))[0]}",
        })
    return unlisted


def _read_backup_overview(automation: dict) -> dict:
    """Backup coverage from the inventory file, with live status for each copy."""
    try:
        import yaml
        with open(BACKUP_INVENTORY) as f:
            inv = yaml.safe_load(f) or {}
    except FileNotFoundError:
        return {'severity': 'warn', 'error': f'Inventory not found: {BACKUP_INVENTORY}', 'entries': [], 'drives': []}
    except Exception as ex:
        return {'severity': 'warn', 'error': f'Inventory unreadable: {ex}', 'entries': [], 'drives': []}

    vm = None
    if any((e.get(k) or {}).get('scheduler') == 'proxmox'
           for e in inv.get('entries') or [] for k in _COPY_KEYS if isinstance(e.get(k), dict)):
        vm = _read_vm_backup_overview()

    live_dags = {e[k]['dag'] for e in inv.get('entries') or [] for k in _COPY_KEYS
                 if isinstance(e.get(k), dict) and e[k].get('dag') and e[k].get('state') in ('ok', 'partial')}
    entries = []
    for e in inv.get('entries') or []:
        copies = {k: _backup_copy(e.get(k), vm, live_dags) for k in _COPY_KEYS}
        working = sum(1 for c in copies.values()
                      if c['state'] in ('ok', 'partial') and (c['live'] or {}).get('severity') != 'crit')
        # A shadow copy is a test run, not a copy: its live status shows, but it
        # never counts as working and a failed run is a warning, not an outage.
        failed = any((c['live'] or {}).get('severity') == 'crit' for c in copies.values() if c['state'] != 'shadow')
        shadow_failed = any((c['live'] or {}).get('severity') == 'crit' for c in copies.values() if c['state'] == 'shadow')
        priority = e.get('priority')
        if failed:
            severity = 'crit'
        elif working == 0 and priority in ('P0', 'P1'):
            severity = 'crit'
        elif working == 0 and priority is None:
            severity = 'warn'
        elif working < 2 and priority == 'P0':
            severity = 'warn'
        elif any(c['state'] == 'partial' for c in copies.values()) or shadow_failed:
            severity = 'warn'
        else:
            severity = 'ok'
        entries.append({
            'name': e.get('name'),
            'source': e.get('source'),
            'priority': priority,
            'size': e.get('size'),
            'why': e.get('why'),
            'copies': copies,
            'restore_test': e.get('restore_test'),
            'working_copies': working,
            'severity': severity,
        })

    unlisted = _unlisted_backup_dags(inv)
    sevs = [e['severity'] for e in entries] + [u['severity'] for u in unlisted]
    return {
        'severity': 'crit' if 'crit' in sevs else 'warn' if 'warn' in sevs else 'ok',
        'unlisted': unlisted,
        'source': BACKUP_INVENTORY,
        'updated': datetime.fromtimestamp(os.path.getmtime(BACKUP_INVENTORY)).isoformat(),
        'entries': entries,
        'drives': inv.get('drives') or [],
        'offsite': inv.get('offsite'),
        'error': None,
    }


def _parse_proxmox_cron_line(line: str) -> tuple[str, str] | None:
    s = line.strip()
    if not s or s.startswith('#'):
        return None
    parts = s.split()
    if len(parts) < 6:
        return None
    schedule = ' '.join(parts[:5])
    command = ' '.join(parts[5:])
    return schedule, command


def _read_automation() -> dict:
    cron_entries: list[dict] = []
    timer_entries: list[dict] = []
    container_jobs: list[dict] = []
    user_cron_unavailable = None

    # user crontab
    code, out, err = _run_cmd(['crontab', '-l'], timeout=10)
    if code == 0:
        for ln in out.splitlines():
            parsed = _parse_cron_line(ln)
            if not parsed:
                continue
            schedule, command = parsed
            entry = _normalized_cron_entry('user_crontab', schedule, command)
            if entry:
                cron_entries.append(entry)
    else:
        user_cron_unavailable = {
            'source': 'user_crontab',
            'schedule': None,
            'schedule_human': None,
            'command': f'unavailable: {err or "no crontab"}',
            'description': 'Could not read user crontab from dashboard runtime.',
            'next_run': None,
            'script_exists': None,
            'last_seen': None,
            'last_seen_raw': None,
            'log_path': None,
            'severity': 'warn',
        }

    # host cron files (if mounted)
    spool_candidates = sorted(glob.glob('/host_var_spool_cron/*')) + sorted(glob.glob('/host_var_spool_cron/crontabs/*'))
    for host_file in ['/host_etc/crontab'] + sorted(glob.glob('/host_etc/cron.d/*')) + spool_candidates:
        if not os.path.isfile(host_file):
            continue
        try:
            with open(host_file) as f:
                for ln in f:
                    s = ln.strip()
                    if not s or s.startswith('#'):
                        continue
                    parts = s.split()
                    # /etc/crontab format includes user column
                    if len(parts) >= 7:
                        schedule = ' '.join(parts[:5])
                        command = ' '.join(parts[6:])
                    else:
                        parsed = _parse_cron_line(s)
                        if not parsed:
                            continue
                        schedule, command = parsed
                    entry = _normalized_cron_entry(os.path.basename(host_file), schedule, command)
                    if entry:
                        cron_entries.append(entry)
        except Exception:
            continue

    # Only show the "no user crontab" note if we found no actual cron jobs.
    if not cron_entries and user_cron_unavailable:
        cron_entries.append(user_cron_unavailable)

    # systemd timers (best effort)
    code, out, _ = _run_cmd(['systemctl', 'list-timers', '--all', '--no-pager', '--no-legend'], timeout=15)
    if code == 0:
        for ln in out.splitlines():
            ln = re.sub(r'\s+', ' ', ln.strip())
            if not ln:
                continue
            # NEXT LEFT LAST PASSED UNIT ACTIVATES
            parts = ln.split(' ')
            if len(parts) < 6:
                continue
            unit = parts[-2]
            activates = parts[-1]
            timer_entries.append({
                'unit': unit,
                'activates': activates,
                'raw': ln,
                'severity': 'ok',
            })
    else:
        timer_entries.append({
            'unit': 'systemd-unavailable',
            'activates': 'n/a',
            'raw': 'Systemd timers are not accessible from this container runtime.',
            'severity': 'warn',
        })

    # Optional automation-related container statuses
    for name in AUTOMATION_CONTAINERS:
        code, out, _ = _run_cmd(['docker', 'inspect', '--format', '{{.State.Status}}|{{.State.Health.Status}}', name], timeout=8)
        if code != 0:
            container_jobs.append({'name': name, 'state': 'missing', 'health': None, 'severity': 'warn'})
            continue
        state, health = (out.split('|', 1) + [''])[:2]
        sev = 'ok'
        if state != 'running':
            sev = 'crit'
        elif health and health not in ('healthy', '<no value>'):
            sev = 'warn'
        container_jobs.append({'name': name, 'state': state, 'health': (None if health == '<no value>' else health), 'severity': sev})

    overall = 'ok'
    if any(e.get('severity') == 'crit' for e in cron_entries + timer_entries):
        overall = 'crit'
    elif any(e.get('severity') == 'warn' for e in cron_entries + timer_entries + container_jobs):
        overall = 'warn'

    return {
        'severity': overall,
        'cron': cron_entries,
        'timers': timer_entries,
        'automation_containers': container_jobs,
    }


def _read_mount_inventory() -> dict:
    ignored_fs = {
        'proc', 'sysfs', 'devtmpfs', 'devpts', 'tmpfs', 'overlay', 'squashfs',
        'cgroup', 'cgroup2', 'mqueue', 'pstore', 'debugfs', 'tracefs', 'securityfs'
    }
    mounts: list[dict] = []
    try:
        with open('/proc/mounts') as f:
            for ln in f:
                parts = ln.split()
                if len(parts) < 3:
                    continue
                device, mnt, fs = parts[:3]
                if fs in ignored_fs:
                    continue
                # Hide container runtime internals that overwhelm the UI.
                if '/overlay2/' in mnt or '/containers/' in mnt:
                    continue
                if not (mnt == '/' or mnt.startswith('/mnt/') or mnt.startswith('/home/')):
                    continue
                # Keep mount inventory concise at the top level.
                if mnt.startswith('/mnt/') and mnt.count('/') > 2:
                    continue
                disk = _read_disk(mnt)
                mounts.append({
                    'mountpoint': mnt,
                    'device': device,
                    'fstype': fs,
                    'used_gb': disk['used_gb'],
                    'total_gb': disk['total_gb'],
                    'pct': disk['pct'],
                    'severity': 'crit' if disk['pct'] >= 93 else 'warn' if disk['pct'] >= 85 else 'ok',
                })
    except Exception:
        pass

    # dedupe by mountpoint
    uniq = {}
    for m in mounts:
        uniq[m['mountpoint']] = m
    mounts = sorted(uniq.values(), key=lambda x: x['pct'], reverse=True)

    overall = 'ok'
    if any(m['severity'] == 'crit' for m in mounts):
        overall = 'crit'
    elif any(m['severity'] == 'warn' for m in mounts):
        overall = 'warn'

    return {'severity': overall, 'mounts': mounts}


def _read_network_health() -> dict:
    # default route
    code, route_out, _ = _run_cmd(['ip', 'route', 'show', 'default'], timeout=8)
    default_route = route_out.splitlines()[0] if code == 0 and route_out else None

    # basic connectivity
    ping_ms = None
    internet_up = False
    code, ping_out, _ = _run_cmd(['ping', '-c', '1', '-W', '2', '1.1.1.1'], timeout=5)
    if code == 0:
        internet_up = True
        m = re.search(r'time=([0-9.]+)\s*ms', ping_out)
        if m:
            ping_ms = float(m.group(1))

    # dns test
    dns_ok = False
    code, _, _ = _run_cmd(['getent', 'hosts', 'github.com'], timeout=6)
    if code == 0:
        dns_ok = True

    # tailscale (CLI optional)
    tailscale = {'available': False, 'backend_state': None, 'self_ip': None, 'severity': 'warn'}
    if shutil.which('tailscale'):
        tailscale['available'] = True
        code, out, _ = _run_cmd(['tailscale', 'status', '--json'], timeout=8)
        if code == 0 and out:
            try:
                d = json.loads(out)
                backend = d.get('BackendState')
                tailscale.update({
                    'backend_state': backend,
                    'self_ip': (d.get('Self', {}) or {}).get('TailscaleIPs', [None])[0],
                    'severity': 'ok' if backend == 'Running' else 'warn',
                })
            except Exception:
                tailscale['severity'] = 'warn'
    else:
        # Fall back to interface detection in host net namespace.
        code, out, _ = _run_cmd(['ip', '-o', '-4', 'addr', 'show', 'tailscale0'], timeout=6)
        if code == 0 and out:
            m = re.search(r'inet\s+([0-9.]+/[0-9]+)', out)
            tailscale.update({
                'available': True,
                'backend_state': 'Running (interface detected)',
                'self_ip': m.group(1) if m else None,
                'severity': 'ok',
            })

    # mullvad via container status if present (try exact then fuzzy name match)
    mullvad = {'state': 'unknown', 'health': None, 'severity': 'warn'}
    mullvad_name = 'mullvad-vpn'
    code, out, _ = _run_cmd(['docker', 'inspect', '--format', '{{.State.Status}}|{{.State.Health.Status}}', mullvad_name], timeout=8)
    if code != 0:
        c2, out2, _ = _run_cmd(['sh', '-c', "docker ps -a --format '{{.Names}}' | grep -i mullvad | head -n 1"], timeout=8)
        if c2 == 0 and out2:
            mullvad_name = out2.strip()
            code, out, _ = _run_cmd(['docker', 'inspect', '--format', '{{.State.Status}}|{{.State.Health.Status}}', mullvad_name], timeout=8)
    if code == 0:
        state, health = (out.split('|', 1) + [''])[:2]
        mullvad = {
            'name': mullvad_name,
            'state': state,
            'health': None if health == '<no value>' else health,
            'severity': 'ok' if state == 'running' and health != 'unhealthy' else 'warn',
        }
    else:
        mullvad = {'name': mullvad_name, 'state': 'missing', 'health': None, 'severity': 'warn'}

    # active interfaces
    interfaces: list[dict] = []
    code, out, _ = _run_cmd(['ip', '-o', '-4', 'addr', 'show'], timeout=8)
    if code == 0 and out:
        for ln in out.splitlines():
            m = re.search(r'^\d+:\s+([^\s]+)\s+inet\s+([0-9.]+/[0-9]+)', ln)
            if not m:
                continue
            iface = m.group(1)
            cidr = m.group(2)
            if iface == 'lo':
                continue
            # Filter noisy bridge/docker internals; keep primary + VPN interfaces.
            if iface.startswith('br-') or iface.startswith('docker') or iface.startswith('veth'):
                continue
            interfaces.append({'name': iface, 'addr': cidr})

    # lightweight HTTP probe
    probe = {'ok': False, 'connect_s': None, 'ttfb_s': None, 'download_bytes_per_s': None}
    code, out, _ = _run_cmd([
        'curl', '-sS', '-o', '/dev/null',
        '-w', '%{time_connect}|%{time_starttransfer}|%{speed_download}',
        '--max-time', '8',
        'https://speed.cloudflare.com/__down?bytes=2000000'
    ], timeout=10)
    if code == 0 and out and '|' in out:
        try:
            tc, tt, sp = out.split('|')
            probe = {
                'ok': True,
                'connect_s': float(tc),
                'ttfb_s': float(tt),
                'download_bytes_per_s': float(sp),
            }
        except Exception:
            pass

    # real-time throughput sample over 1 second
    def net_totals() -> tuple[int, int]:
        rx = 0
        tx = 0
        try:
            with open('/proc/net/dev') as f:
                for ln in f.readlines()[2:]:
                    if ':' not in ln:
                        continue
                    iface, vals = ln.split(':', 1)
                    iface = iface.strip()
                    if iface in ('lo',):
                        continue
                    cols = vals.split()
                    if len(cols) >= 10:
                        rx += int(cols[0])
                        tx += int(cols[8])
        except Exception:
            pass
        return rx, tx

    rx1, tx1 = net_totals()
    time.sleep(1)
    rx2, tx2 = net_totals()
    rx_rate = max(rx2 - rx1, 0)
    tx_rate = max(tx2 - tx1, 0)

    overall = 'ok'
    if not internet_up or not dns_ok:
        overall = 'crit'
    elif (tailscale.get('severity') == 'warn') or (mullvad.get('severity') == 'warn'):
        overall = 'warn'

    return {
        'severity': overall,
        'default_route': default_route,
        'internet_up': internet_up,
        'dns_ok': dns_ok,
        'ping_ms': ping_ms,
        'interfaces': interfaces,
        'probe': probe,
        'rx_bytes_per_s': rx_rate,
        'tx_bytes_per_s': tx_rate,
        'tailscale': tailscale,
        'mullvad': mullvad,
    }


def _read_docker_overview() -> dict:
    code, ps_out, _ = _run_cmd(['docker', 'ps', '-a', '--format', '{{.Names}}|{{.Status}}'], timeout=10)
    containers_total = 0
    containers_running = 0
    if code == 0 and ps_out:
        rows = [ln for ln in ps_out.splitlines() if '|' in ln]
        containers_total = len(rows)
        containers_running = sum(1 for ln in rows if ln.split('|', 1)[1].lower().startswith('up'))

    code, img_out, _ = _run_cmd(['sh', '-c', 'docker images -q | wc -l'], timeout=10)
    images_total = int(img_out.strip()) if code == 0 and img_out.strip().isdigit() else 0

    code, dangling_out, _ = _run_cmd(['sh', '-c', 'docker images -f dangling=true -q | wc -l'], timeout=10)
    dangling_images = int(dangling_out.strip()) if code == 0 and dangling_out.strip().isdigit() else 0

    code, vol_out, _ = _run_cmd(['sh', '-c', 'docker volume ls -qf dangling=true | wc -l'], timeout=10)
    dangling_volumes = int(vol_out.strip()) if code == 0 and vol_out.strip().isdigit() else 0

    code, df_out, _ = _run_cmd(['docker', 'system', 'df'], timeout=15)
    reclaimable_summary = None
    if code == 0 and df_out:
        for ln in df_out.splitlines():
            if ln.strip().startswith('Images') or ln.strip().startswith('Containers') or ln.strip().startswith('Local Volumes'):
                continue
            if 'Reclaimable' in ln:
                continue
        m = re.search(r'Total space reclaimable:\s*([^\n]+)', df_out)
        if m:
            reclaimable_summary = m.group(1).strip()

    sev = 'ok'
    if dangling_images > 20 or dangling_volumes > 20:
        sev = 'warn'

    return {
        'severity': sev,
        'containers_total': containers_total,
        'containers_running': containers_running,
        'images_total': images_total,
        'dangling_images': dangling_images,
        'dangling_volumes': dangling_volumes,
        'reclaimable_summary': reclaimable_summary,
    }


def _read_host_config() -> dict:
    fstab_path = '/host_etc/fstab' if os.path.exists('/host_etc/fstab') else '/etc/fstab'
    fstab_entries = 0
    fstab_mounts: list[dict] = []
    if os.path.exists(fstab_path):
        try:
            with open(fstab_path) as f:
                for ln in f:
                    s = ln.strip()
                    if s and not s.startswith('#'):
                        fstab_entries += 1
                        parts = s.split()
                        if len(parts) >= 3:
                            mountpoint = parts[1]
                            fs = parts[2]
                            is_mounted = os.path.ismount(mountpoint)
                            fstab_mounts.append({
                                'mountpoint': mountpoint,
                                'fstype': fs,
                                'mounted': is_mounted,
                                'severity': 'ok' if is_mounted else 'warn',
                            })
        except Exception:
            fstab_entries = 0

    iptables_available = shutil.which('iptables-save') is not None
    iptables_rules = None
    iptables_error = None
    if iptables_available:
        code, out, err = _run_cmd(['iptables-save'], timeout=8)
        if code == 0:
            iptables_rules = len([ln for ln in out.splitlines() if ln.startswith('-A ')])
        else:
            iptables_error = err or 'Permission or runtime access issue'

    return {
        'severity': 'ok' if fstab_entries > 0 else 'warn',
        'fstab_path': fstab_path if os.path.exists(fstab_path) else None,
        'fstab_entries': fstab_entries,
        'fstab_mounts': fstab_mounts,
        'iptables_available': iptables_available,
        'iptables_rules': iptables_rules,
        'iptables_error': iptables_error,
    }


def _read_proxmox_info() -> dict:
    """Best-effort Proxmox backup visibility via optional SSH target env vars."""
    ssh_base, err = _build_proxmox_ssh_base()
    if not ssh_base or err:
        return {
            'severity': 'warn',
            'configured': False,
            'summary': 'Set PROXMOX_SSH_HOST (and key-based SSH) to enable backup visibility',
            'backups': [],
        }

    code, out, err = _run_cmd(ssh_base + ["ls -1t /mnt/boston/proxmox-backups/dump 2>/dev/null | head -20"], timeout=12)
    if code != 0:
        return {
            'severity': 'warn',
            'configured': True,
            'summary': f'Could not read Proxmox backups: {err or "SSH failed"}',
            'backups': [],
            'mounts': [],
            'cron': [],
        }

    backups = [ln for ln in out.splitlines() if ln.strip()]

    # Proxmox mount inventory
    m_code, m_out, _ = _run_cmd(ssh_base + ["df -h --output=source,size,used,avail,pcent,target /mnt/* 2>/dev/null | tail -n +2"], timeout=12)
    mounts = []
    if m_code == 0 and m_out:
        for ln in m_out.splitlines():
            p = ln.split()
            if len(p) >= 6:
                mounts.append({
                    'source': p[0],
                    'size': p[1],
                    'used': p[2],
                    'avail': p[3],
                    'pcent': p[4],
                    'target': p[5],
                })

    # Proxmox user crontab (defaults to brandon user)
    c_code, c_out, _ = _run_cmd(ssh_base + ["crontab -l 2>/dev/null | sed '/^#/d;/^$/d' | head -50"], timeout=10)
    cron_lines = [ln for ln in c_out.splitlines() if ln.strip()] if c_code == 0 and c_out else []

    backup_logs: dict[str, dict] = {}
    for script_name in ('backup-script.sh', 'backup-external.sh'):
        status = _read_backup_log_status_remote(ssh_base, script_name)
        if status:
            backup_logs[script_name] = status

    sev = 'ok' if backups else 'warn'
    return {
        'severity': sev,
        'configured': True,
        'summary': f'Found {len(backups)} backup item(s) in /mnt/boston/proxmox-backups/dump',
        'backups': backups,
        'mounts': mounts,
        'cron': cron_lines,
        'backup_logs': backup_logs,
    }


def _collect_extended() -> dict:
    repos = _read_git_repos()
    automation = _read_automation()
    disks = _read_mount_inventory()
    network = _read_network_health()
    docker = _read_docker_overview()
    host_cfg = _read_host_config()
    proxmox = _read_proxmox_info()

    # Merge Proxmox cron jobs into the main automation list for one unified view.
    for ln in proxmox.get('cron', [])[:50]:
        parsed = _parse_proxmox_cron_line(ln)
        if not parsed:
            continue
        schedule, command = parsed
        entry = _normalized_cron_entry('proxmox_root_crontab', schedule, command)
        if entry:
            automation['cron'].append(entry)

    # For backup scripts that now log directly under brandon, prefer remote log status.
    backup_logs = proxmox.get('backup_logs', {}) or {}
    for entry in automation.get('cron', []):
        command = entry.get('command', '')
        cmd_base = os.path.basename((command.strip().split()[0] if command.strip() else ''))
        remote = backup_logs.get(cmd_base)
        if not remote:
            continue
        if remote.get('time'):
            entry['last_seen'] = remote['time']
        if remote.get('log_path'):
            entry['log_path'] = remote['log_path']
        if remote.get('status_note'):
            entry['status_note'] = remote['status_note']
        if remote.get('severity') in ('ok', 'warn', 'crit') and entry.get('severity') != 'crit':
            entry['severity'] = remote['severity']

    backups = _read_backup_overview(automation)

    if any(e.get('severity') == 'crit' for e in automation.get('cron', []) + automation.get('timers', [])):
        automation['severity'] = 'crit'
    elif any(e.get('severity') == 'warn' for e in automation.get('cron', []) + automation.get('timers', []) + automation.get('automation_containers', [])):
        automation['severity'] = 'warn'
    else:
        automation['severity'] = 'ok'

    severities = [repos['severity'], backups['severity'], automation['severity'], disks['severity'], network['severity'], docker['severity'], host_cfg['severity'], proxmox['severity']]
    overall = 'ok'
    if 'crit' in severities:
        overall = 'crit'
    elif 'warn' in severities:
        overall = 'warn'

    return {
        'ts': int(time.time()),
        'overall': overall,
        'repos': repos,
        'backups': backups,
        'automation': automation,
        'disks': disks,
        'network': network,
        'docker': docker,
        'host_config': host_cfg,
        'proxmox': proxmox,
    }


def _overall_from_sections(ext: dict) -> str:
    severities = []
    for key in ('repos', 'backups', 'automation', 'disks', 'network', 'docker', 'host_config', 'proxmox'):
        sev = (ext.get(key) or {}).get('severity') if isinstance(ext.get(key), dict) else None
        if sev:
            severities.append(sev)
    if 'crit' in severities:
        return 'crit'
    if 'warn' in severities:
        return 'warn'
    return 'ok'


def _read_cluster_services() -> list[dict]:
    """Services migrated to k3s ("platform": "k3s" in services.json, #64). The Dashboard has no
    kube access, so their state is the card URL probe: up, down, or unknown before the first probe."""
    with _card_health_lock:
        health = dict(_card_health)
    out = []
    for s in _load_services()['services']:
        if s.get('platform') != 'k3s':
            continue
        h = health.get(s.get('url'))
        state = 'unknown' if not h else 'up' if h['ok'] else 'down'
        out.append({'key': s['key'], 'label': s['name'], 'url': s.get('url'), 'owner': s.get('owner'),
                    'state': state, 'code': (h or {}).get('code'), 'error': (h or {}).get('error')})
    return out


def _collect() -> dict:
    cpu        = _read_cpu()
    mem        = _read_mem()
    dsk        = _read_disk('/mnt/docker')
    ssd250     = _read_disk('/mnt/ssd250')
    nas        = _read_disk('/mnt/boston')
    external   = _read_disk('/mnt/external')
    ctrs       = _read_containers()
    ctr_stats  = _read_container_stats()   # per-container CPU/RAM for pie charts
    drive_inventory = _read_drive_inventory_remote() + _read_pve01_drives()

    # Many hosts map Docker data onto /mnt/ssd250; use it when /mnt/docker is unavailable.
    docker_effective = dsk if dsk.get('total_gb', 0) > 0 else ssd250

    # If dashboard is running on a different host namespace, pull selected disk usage from Proxmox.
    remote_disks = _read_proxmox_disks_remote()
    if remote_disks.get('ssd250_disk'):
        ssd250 = remote_disks['ssd250_disk']
    if remote_disks.get('external_disk'):
        external = remote_disks['external_disk']

    # Compose bind-mounts /mnt/{external,ssd250} into this container. When the drive
    # is not actually mounted, Docker still creates the directory, so it resolves to the host
    # root filesystem and _read_disk reports *its* usage as the drive's (e.g. an unplugged
    # external showing 86%). drive_inventory (df over SSH on Proxmox) is authoritative about
    # what is really mounted, so blank those readings out instead of trusting the local stat.
    unmounted = {d['id'] for d in drive_inventory if d.get('mounted') is False}
    blank = lambda: {'used_gb': 0, 'total_gb': 0, 'pct': 0}
    if 'ssd250_disk' in unmounted:
        ssd250 = blank()
    if 'external_disk' in unmounted:
        external = blank()

    cluster = _read_cluster_services()

    ram_pct  = int(mem['ram_used_mb']  / mem['ram_total_mb']  * 100) if mem['ram_total_mb']  else 0
    swap_pct = int(mem['swap_used_mb'] / mem['swap_total_mb'] * 100) if mem['swap_total_mb'] else 0
    mem_pressure = _read_mem_pressure()
    swap_sev = _sev(mem_pressure, 'swap') if mem_pressure is not None else 'ok'

    sevs = [_sev(cpu['pct'], 'cpu'), _sev(ram_pct, 'ram'), swap_sev,
            _sev(docker_effective['pct'], 'docker_disk'), _sev(ssd250['pct'], 'ssd250_disk'),
            _sev(nas['pct'], 'nas_disk'),
            _sev(external['pct'], 'external_disk')]
    for d in drive_inventory:
        if d.get('severity') in ('warn', 'crit'):
            sevs.append(d['severity'])
    ctr_problem = any(
        (c['state'] == 'missing' or c['state'] == 'stopped' or c['health'] == 'unhealthy')
        and not (c.get('optional') and c['state'] == 'idle')
        for c in ctrs
    )
    ctr_problem = ctr_problem or any(s['state'] == 'down' for s in cluster)
    overall = ('crit' if ('crit' in sevs or ctr_problem) else
               'warn' if 'warn' in sevs else 'ok')

    return {
        'ts': int(time.time()),
        'overall': overall,
        'cpu':           {**cpu, 'severity': _sev(cpu['pct'], 'cpu')},
        'ram':           {'used_mb': mem['ram_used_mb'], 'total_mb': mem['ram_total_mb'],
                          'pct': ram_pct, 'severity': _sev(ram_pct, 'ram')},
        'swap':          {'used_mb': mem['swap_used_mb'], 'total_mb': mem['swap_total_mb'],
                          'pct': swap_pct, 'pressure': mem_pressure, 'severity': swap_sev},
        'docker_disk':   {**docker_effective, 'severity': _sev(docker_effective['pct'], 'docker_disk')},
        'ssd250_disk':   {**ssd250, 'severity': _sev(ssd250['pct'], 'ssd250_disk')},
        'nas_disk':      {**nas, 'severity': _sev(nas['pct'], 'nas_disk')},
        'external_disk': {**external, 'severity': _sev(external['pct'], 'external_disk')},
        'drive_inventory': drive_inventory,
        'containers':    ctrs,
        'cluster_services': cluster,
        'container_stats': ctr_stats,
        'thresholds':    THRESHOLDS,
    }


def _persist_snap(snap: dict):
    try:
        con = sqlite3.connect(DB_PATH)
        con.execute('INSERT OR REPLACE INTO metrics VALUES (?,?,?,?,?,?,?,?)', (
            snap['ts'],
            snap['cpu']['pct'],
            snap['ram']['used_mb'],  snap['ram']['total_mb'],
            snap['swap']['used_mb'], snap['swap']['total_mb'],
            snap['docker_disk']['pct'], snap['nas_disk']['pct'],
        ))
        con.execute('DELETE FROM metrics WHERE ts < ?', (snap['ts'] - 30 * 86400,))
        con.commit()
        con.close()
    except Exception as ex:
        logger.warning(f'DB write error: {ex}')


def _metrics_loop():
    _init_db()
    loop_count = 0
    while True:
        try:
            snap = _collect()
            _persist_snap(snap)
            with _status_lock:
                _latest_status.clear()
                _latest_status.update(snap)

            # Extended checks are heavier; refresh every 5 minutes.
            if loop_count % 5 == 0:
                ext = _collect_extended()
                with _extended_lock:
                    _latest_extended.clear()
                    _latest_extended.update(ext)
        except Exception as ex:
            logger.warning(f'Metrics collection error: {ex}')
        loop_count += 1
        time.sleep(60)


# Kick off background collector immediately on startup
threading.Thread(target=_metrics_loop, daemon=True, name='metrics-collector').start()


# =============================================================================
# Card URL health — probes the page each card links to, not just its container.
# A healthy container can still serve a dead page, and some services (the
# GreatReads reader on :8090) are not containers at all.
# =============================================================================

_CARD_HREF_RE = re.compile(r'https?://100\.69\.184\.113:\d+')
SERVICES_FILE = os.path.join(app.static_folder, 'services.json')


def _load_services() -> dict:
    """The service registry (static/services.json): categories + one entry per service (#6)."""
    try:
        with open(SERVICES_FILE) as f:
            return json.load(f)
    except Exception as ex:
        logger.warning(f'Service registry read failed: {ex}')
        return {'categories': [], 'services': []}
_card_health: dict = {}
_card_health_lock = threading.Lock()


def _card_urls() -> list[str]:
    """Every http(s) service URL in the registry: this server's, and pve01/k3s ones (#51)."""
    return sorted({svc['url'] for svc in _load_services()['services']
                   if re.match(r'https?://', svc.get('url') or '')})


# Empty = request the card URL exactly as Brandon opens it (Tailscale IP). Set to override.
PROBE_HOST = os.environ.get('PROBE_HOST', '')


def _verified_urls() -> set:
    """Rows marked tls_verify: their certificate must be valid, so an expired one shows red (#53)."""
    return {svc['url'] for svc in _load_services()['services'] if svc.get('tls_verify')}


def _probe_card_url(href: str, verify: bool = False) -> dict:
    """Probe a card URL at its own address, the one Brandon opens. Loopback misses ports with no
    docker-proxy listener (Immich :2283, #36); LAN misses Tailscale-only binds (MuseForge Studio, #38).
    Any answer below 500 counts as up: 401/403 still mean the service is serving."""
    m = _CARD_HREF_RE.match(href) and re.match(r'(https?)://[^:/]+:(\d+)(.*)', href)
    started = time.time()
    try:
        # PROBE_HOST only rewrites this server's URLs; other hosts are probed as they are.
        target = (f'{m.group(1)}://{PROBE_HOST}:{m.group(2)}{m.group(3) or "/"}'
                  if PROBE_HOST and m else href)
        r = requests.get(target, timeout=5,
                         verify=verify, allow_redirects=True, stream=True)
        r.close()
        ok = r.status_code < 500
        return {'ok': ok, 'code': r.status_code, 'ms': int((time.time() - started) * 1000),
                'error': None if ok else f'HTTP {r.status_code}', 'ts': int(time.time())}
    except requests.RequestException as ex:
        return {'ok': False, 'code': None, 'ms': int((time.time() - started) * 1000),
                'error': type(ex).__name__, 'ts': int(time.time())}


def _card_health_loop():
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    while True:
        try:
            verified = _verified_urls()
            results = {href: _probe_card_url(href, href in verified) for href in _card_urls()}
            with _card_health_lock:
                _card_health.clear()
                _card_health.update(results)
            down = [h for h, r in results.items() if not r['ok']]
            if down:
                logger.info(f'Card URLs down: {down}')
        except Exception as ex:
            logger.warning(f'Card health error: {ex}')
        time.sleep(60)


threading.Thread(target=_card_health_loop, daemon=True, name='card-health').start()


@app.route('/api/cards/health')
def cards_health():
    """Latest probe result per card URL, keyed by the card's href."""
    with _card_health_lock:
        return jsonify(dict(_card_health))


def _prom_label(value) -> str:
    return str(value or '').replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n')


@app.route('/metrics')
def card_metrics():
    """The card probe for Prometheus (#66): every card in services.json, so a new card is
    watched the moment it is added. Scraped as job dashboard-cards; rules live in
    docker/monitoring/prometheus/rules/services.yml."""
    with _card_health_lock:
        health = dict(_card_health)
    lines = ['# HELP dashboard_card_up 1 if the card URL answered below 500 on the last probe.',
             '# TYPE dashboard_card_up gauge']
    stamps = ['# HELP dashboard_card_probe_timestamp_seconds When the card URL was last probed.',
              '# TYPE dashboard_card_probe_timestamp_seconds gauge']
    for svc in _load_services()['services']:
        r = health.get(svc.get('url'))
        if not r:
            continue
        labels = ','.join(f'{k}="{_prom_label(svc.get(k))}"' for k in ('key', 'name', 'owner', 'url'))
        lines.append(f'dashboard_card_up{{{labels}}} {1 if r["ok"] else 0}')
        stamps.append(f'dashboard_card_probe_timestamp_seconds{{{labels}}} {r["ts"]}')
    return '\n'.join(lines + stamps) + '\n', 200, {'Content-Type': 'text/plain; version=0.0.4'}


@app.route('/api/restart/<service_id>', methods=['POST'])
def restart_container(service_id):
    """Restart a Docker container."""
    if service_id not in CONTAINERS:
        return jsonify({'error': 'Unknown service'}), 404

    container_name = CONTAINERS[service_id]['name']

    try:
        logger.info(f"Restarting container: {container_name}")
        result = subprocess.run(
            ['docker', 'restart', container_name],
            capture_output=True,
            text=True,
            timeout=30
        )

        if result.returncode == 0:
            logger.info(f"Successfully restarted {container_name}")
            return jsonify({'success': True, 'message': f'Restarted {container_name}'})
        else:
            logger.error(f"Failed to restart {container_name}: {result.stderr}")
            return jsonify({'error': result.stderr}), 500

    except subprocess.TimeoutExpired:
        return jsonify({'error': 'Restart timed out'}), 500
    except Exception as e:
        logger.error(f"Error restarting {container_name}: {str(e)}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/recreate/<service_id>', methods=['POST'])
def recreate_container(service_id):
    """Recreate a Docker container using docker compose."""
    if service_id not in CONTAINERS:
        return jsonify({'error': 'Unknown service'}), 404

    compose_dir = CONTAINERS[service_id]['compose_dir']
    container_name = CONTAINERS[service_id]['name']
    service_name = CONTAINERS[service_id]['service']
    compose_file = CONTAINERS[service_id].get('compose_file')

    try:
        logger.info(f"Recreating container: {container_name} (service: {service_name}) in {compose_dir}")
        compose_cmd = ['docker', 'compose']
        if compose_file:
            compose_cmd += ['-f', compose_file]
        # HOME as on the host: compose files that mount ${HOME}/... (WorkForge's Jira login)
        # would otherwise resolve to this container's /root and mount a missing path (#80).
        result = subprocess.run(
            compose_cmd + ['up', '-d', '--force-recreate', service_name],
            cwd=compose_dir if compose_dir.startswith('/') else f'/home/brandon/projects/docker/{compose_dir}',
            env={**os.environ, 'HOME': '/home/brandon'},
            capture_output=True,
            text=True,
            timeout=120
        )

        if result.returncode == 0:
            logger.info(f"Successfully recreated {container_name}")
            return jsonify({'success': True, 'message': f'Recreated {container_name}'})
        else:
            logger.error(f"Failed to recreate {container_name}: {result.stderr}")
            return jsonify({'error': result.stderr}), 500

    except subprocess.TimeoutExpired:
        return jsonify({'error': 'Recreate timed out'}), 500
    except Exception as e:
        logger.error(f"Error recreating {container_name}: {str(e)}")
        return jsonify({'error': str(e)}), 500

JELLYFIN_URL = os.environ.get('JELLYFIN_URL', 'http://100.123.154.40:8096')

def _trigger_jellyfin_scan():
    """Fire a Jellyfin library refresh (runs in a background thread)."""
    api_key = os.environ.get('JELLYFIN_API_KEY', '')
    if not api_key:
        logger.warning("Jellyfin scan skipped: JELLYFIN_API_KEY not set")
        return
    try:
        url = f'{JELLYFIN_URL}/Library/Refresh?api_key={api_key}'
        response = requests.post(url, timeout=30)
        if response.status_code in (200, 204):
            logger.info("Jellyfin library scan triggered successfully")
        else:
            logger.error(f"Jellyfin scan returned unexpected status {response.status_code}")
    except Exception as e:
        logger.error(f"Jellyfin scan error: {e}")

@app.route('/api/scan/jellyfin', methods=['POST'])
def scan_jellyfin():
    """Trigger a library scan on Jellyfin (fire-and-forget)."""
    api_key = os.environ.get('JELLYFIN_API_KEY', '')
    if not api_key:
        return jsonify({'error': 'JELLYFIN_API_KEY environment variable not set'}), 500

    threading.Thread(target=_trigger_jellyfin_scan, daemon=True).start()
    logger.info("Jellyfin library scan dispatched")
    return jsonify({'success': True, 'message': 'Jellyfin library scan started'})

@app.route('/api/scan/audiobookshelf', methods=['POST'])
def scan_audiobookshelf():
    """Trigger a library scan on Audiobookshelf."""
    try:
        # Audiobookshelf API endpoint for library scan
        # Note: This requires an API token to be configured
        # Users should set the AUDIOBOOKSHELF_API_TOKEN environment variable
        api_token = os.environ.get('AUDIOBOOKSHELF_API_TOKEN', '')

        if not api_token:
            return jsonify({'error': 'AUDIOBOOKSHELF_API_TOKEN environment variable not set'}), 500

        audiobookshelf_url = 'http://100.123.154.40:13378'

        # First, get the library ID (assuming first library, or we could make this configurable)
        headers = {'Authorization': f'Bearer {api_token}'}
        libraries_url = f'{audiobookshelf_url}/api/libraries'

        logger.info(f"Getting Audiobookshelf libraries")
        libraries_response = requests.get(libraries_url, headers=headers, timeout=10)

        if libraries_response.status_code != 200:
            logger.error(f"Failed to get Audiobookshelf libraries: {libraries_response.status_code}")
            return jsonify({'error': f'Failed to get libraries: {libraries_response.status_code}'}), 500

        libraries = libraries_response.json().get('libraries', [])
        if not libraries:
            return jsonify({'error': 'No libraries found in Audiobookshelf'}), 404

        # Scan all libraries
        scan_results = []
        for library in libraries:
            library_id = library.get('id')
            scan_url = f'{audiobookshelf_url}/api/libraries/{library_id}/scan'

            logger.info(f"Triggering Audiobookshelf library scan for library {library_id}")
            scan_response = requests.post(scan_url, headers=headers, timeout=10)

            if scan_response.status_code == 200:
                scan_results.append(f"Library {library.get('name', library_id)} scan started")
            else:
                scan_results.append(f"Library {library.get('name', library_id)} scan failed")

        logger.info("Successfully triggered Audiobookshelf library scans")
        return jsonify({'success': True, 'message': ', '.join(scan_results)})

    except requests.exceptions.Timeout:
        return jsonify({'error': 'Request to Audiobookshelf timed out'}), 500
    except Exception as e:
        logger.error(f"Error triggering Audiobookshelf scan: {str(e)}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/tag/stash', methods=['POST'])
def tag_stash():
    """Trigger StashDB identify + auto-tagging on Stash via its GraphQL API."""
    graphql_url = 'http://localhost:9999/graphql'
    headers = {'Content-Type': 'application/json'}

    # Optionally include API key if configured
    api_key = os.environ.get('STASH_API_KEY', '')
    if api_key:
        headers['ApiKey'] = api_key

    stashdb_endpoint = os.environ.get('STASHDB_ENDPOINT', 'https://stashdb.org/graphql')

    jobs = []

    try:
        # Step 1: Identify scenes via StashDB fingerprint matching
        identify_query = """
        mutation {
            metadataIdentify(input: {
                sources: [{ source: { stash_box_endpoint: "%s" } }],
                options: { setCoverImage: true, setOrganized: false }
            })
        }
        """ % stashdb_endpoint

        logger.info("Triggering Stash StashDB identify")
        response = requests.post(graphql_url, json={'query': identify_query}, headers=headers, timeout=10)
        if response.status_code == 401:
            return jsonify({'error': 'Authentication failed. Check STASH_API_KEY.'}), 500
        if response.status_code == 200:
            data = response.json()
            if 'errors' not in data:
                jobs.append(f"StashDB identify (job {data['data']['metadataIdentify']})")

        # Step 2: Enrich performers with StashDB profiles (photos, bio, measurements, etc.)
        performer_query = """
        mutation {
            stashBoxBatchPerformerTag(input: {
                stash_box_endpoint: "%s",
                refresh: false,
                createParent: false
            })
        }
        """ % stashdb_endpoint

        logger.info("Triggering Stash performer tagging")
        response = requests.post(graphql_url, json={'query': performer_query}, headers=headers, timeout=10)
        if response.status_code == 200:
            data = response.json()
            if 'errors' not in data:
                jobs.append(f"performer tag (job {data['data']['stashBoxBatchPerformerTag']})")

        # Step 3: Auto-tag scenes by filename against performers/studios/tags already in DB
        autotag_query = """
        mutation {
            metadataAutoTag(input: { performers: ["*"], studios: ["*"], tags: ["*"] })
        }
        """

        logger.info("Triggering Stash auto-tagging")
        response = requests.post(graphql_url, json={'query': autotag_query}, headers=headers, timeout=10)
        if response.status_code == 200:
            data = response.json()
            if 'errors' not in data:
                jobs.append(f"auto-tag (job {data['data']['metadataAutoTag']})")

        if jobs:
            msg = 'Stash jobs started: ' + ', '.join(jobs)
            logger.info(msg)
            return jsonify({'success': True, 'message': msg})
        else:
            return jsonify({'error': 'Failed to start Stash jobs'}), 500

    except requests.exceptions.Timeout:
        return jsonify({'error': 'Request to Stash timed out'}), 500
    except Exception as e:
        logger.error(f"Error triggering Stash tagging: {str(e)}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/settings/paths', methods=['GET', 'POST'])
def settings_paths():
    if request.method == 'GET':
        return jsonify(load_paths())
    data = request.get_json()
    if not data:
        return jsonify({'error': 'No data provided'}), 400
    save_paths(data)
    logger.info("Download paths updated")
    return jsonify({'success': True})

SITES_FILES = {
    'ytdlp':   '/app/data/sites_ytdlp.json',
    'gallery': '/app/data/sites_gallery.json',
}

@app.route('/api/sites/<page>', methods=['GET', 'POST'])
def sites_api(page):
    if page not in SITES_FILES:
        return jsonify({'error': 'Unknown page'}), 400
    fpath = SITES_FILES[page]
    if request.method == 'GET':
        if os.path.exists(fpath):
            with open(fpath) as fp:
                return jsonify(json.load(fp))
        return jsonify([])
    data = request.get_json(force=True)
    os.makedirs('/app/data', exist_ok=True)
    with open(fpath, 'w') as fp:
        json.dump(data, fp, indent=2)
    return jsonify({'ok': True})

@app.route('/api/download/youtube', methods=['POST'])
def download_youtube():
    """Download YouTube video as MP3 audio or full video using yt-dlp."""
    try:
        data = request.get_json()
        if not data or 'url' not in data:
            return jsonify({'error': 'YouTube URL is required'}), 400

        youtube_url = data['url'].strip()
        if not youtube_url:
            return jsonify({'error': 'YouTube URL cannot be empty'}), 400

        # Basic URL validation
        if not ('youtube.com' in youtube_url or 'youtu.be' in youtube_url):
            return jsonify({'error': 'Invalid YouTube URL'}), 400

        # Get download type (default to mp3 for backward compatibility)
        download_type = data.get('type', 'mp3').lower()

        logger.info(f"Starting YouTube download ({download_type}) for URL: {youtube_url}")

        # Build yt-dlp command based on download type
        if download_type == 'video':
            # Download full video in best quality with robust retry options
            cmd = [
                'docker', 'exec', 'yt-dlp-web', 'yt-dlp',
                '--format', 'bestvideo[ext=mp4][height<=1080]+bestaudio[ext=m4a]/bestvideo[ext=mp4]+bestaudio/best[ext=mp4]/best',
                '--merge-output-format', 'mp4',
                '--add-metadata',
                '--no-part',
                '--no-continue',
                '--retries', '10',
                '--fragment-retries', '10',
                '--file-access-retries', '10',
                '--output', '/downloads/video/%(title)s.%(ext)s',
                youtube_url
            ]
            success_msg = 'Video download completed! File saved to /mnt/boston/media/downloads/youtube/video/'
        else:
            # Download audio as MP3 (default)
            cmd = [
                'docker', 'exec', 'yt-dlp-web', 'yt-dlp',
                '--extract-audio',
                '--audio-format', 'mp3',
                '--audio-quality', '0',
                '--embed-thumbnail',
                '--add-metadata',
                '--parse-metadata', '%(title)s:%(meta_title)s',
                '--parse-metadata', '%(uploader)s:%(meta_artist)s',
                '--output', '/downloads/music/%(title)s.%(ext)s',
                youtube_url
            ]
            success_msg = 'MP3 download completed! File saved to /mnt/boston/media/downloads/youtube/music/'

        # Run yt-dlp inside the yt-dlp-web container
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=300  # 5 minute timeout for download
        )

        if result.returncode == 0:
            logger.info(f"Successfully downloaded YouTube {download_type}: {youtube_url}")
            return jsonify({
                'success': True,
                'message': success_msg
            })
        else:
            logger.error(f"Failed to download YouTube {download_type}: {result.stderr}")
            return jsonify({'error': f'Download failed: {result.stderr}'}), 500

    except subprocess.TimeoutExpired:
        return jsonify({'error': 'Download timed out (max 5 minutes)'}), 500
    except Exception as e:
        logger.error(f"Error downloading YouTube video: {str(e)}")
        return jsonify({'error': str(e)}), 500

STASH_VIDEOS_PATH = '/mnt/boston/media/other/Videos/Full'
STASH_GRAPHQL_URL = 'http://localhost:9999/graphql'

@app.route('/api/download/stash-video', methods=['POST'])
def download_stash_video():
    """Download a YouPorn (or other adult site) video to the Stash library, then trigger scan + identify."""
    import re, threading

    data = request.get_json()
    if not data or 'url' not in data:
        return jsonify({'error': 'URL is required'}), 400

    url = data['url'].strip()
    if not url:
        return jsonify({'error': 'URL cannot be empty'}), 400

    logger.info(f"Starting Stash video download for URL: {url}")

    # Download via yt-dlp inside the yt-dlp-web container
    # Filename: "{id} - {title}.mp4" for best Stash scraper compatibility
    cmd = [
        'docker', 'exec', 'yt-dlp-web', 'yt-dlp',
        '--format', 'bestvideo[ext=mp4][height<=1080]+bestaudio[ext=m4a]/bestvideo[ext=mp4]+bestaudio/best[ext=mp4]/best',
        '--merge-output-format', 'mp4',
        '--no-part',
        '--no-continue',
        '--retries', '10',
        '--fragment-retries', '10',
        '--output', '/stash-videos/%(id)s - %(title)s.%(ext)s',
        url
    ]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)

        if result.returncode != 0:
            logger.error(f"yt-dlp failed: {result.stderr}")
            return jsonify({'error': f'Download failed: {result.stderr}'}), 500

        logger.info(f"Download complete, triggering Stash scan + identify")

        # Fire Stash scan + identify in background so we can return immediately
        def trigger_stash():
            stashdb = 'https://stashdb.org/graphql'
            headers = {'Content-Type': 'application/json'}
            # Scan the specific directory for the new file
            scan_q = '{"query": "mutation { metadataScan(input: { paths: [\"%s\"], scanGeneratePhashes: true }) }"}' % STASH_VIDEOS_PATH
            requests.post(STASH_GRAPHQL_URL, data=scan_q, headers=headers, timeout=10)
            # Identify new scenes against StashDB
            identify_q = '{"query": "mutation { metadataIdentify(input: { sources: [{ source: { stash_box_endpoint: \\"%s\\" } }], options: { setCoverImage: true } }) }"}' % stashdb
            requests.post(STASH_GRAPHQL_URL, data=identify_q, headers=headers, timeout=10)

        threading.Thread(target=trigger_stash, daemon=True).start()

        return jsonify({'success': True, 'message': f'Downloaded to Stash library and triggered scan + identify'})

    except subprocess.TimeoutExpired:
        return jsonify({'error': 'Download timed out (max 10 minutes)'}), 500
    except Exception as e:
        logger.error(f"Error downloading stash video: {str(e)}")
        return jsonify({'error': str(e)}), 500

KIDS_MUSIC_MAX_SECONDS = 5 * 60


# YouTube login for yt-dlp-web (age-restricted videos). When YouTube stops accepting it,
# every download fails, so a stale-login error gets one retry without it (#84).
YT_COOKIES_HOST = '/home/brandon/projects/docker/youtube-downloader/cookies.txt'
YT_COOKIES_FILE = '/cookies/youtube.txt'            # the same file inside yt-dlp-web
_YT_STALE_LOGIN = re.compile(r'page needs to be reloaded|sign in to confirm|cookies are no longer valid', re.I)


def _yt_cookie_args() -> list:
    return ['--cookies', YT_COOKIES_FILE] if os.path.exists(YT_COOKIES_HOST) else []


def _yt_without_stale_cookies(cmd: list, err: str, label: str):
    """cmd minus --cookies when yt-dlp's error reads like a stale login, else None (#84)."""
    if '--cookies' not in cmd or not _YT_STALE_LOGIN.search(err or ''):
        return None
    why = _YT_STALE_LOGIN.search(err).group(0)
    logger.warning(f'{label}: yt-dlp failed with cookies ("{why}"); {YT_COOKIES_HOST} looks stale, '
                   f'retrying without it. Re-export the YouTube cookies to fix age-restricted videos.')
    i = cmd.index('--cookies')
    return cmd[:i] + cmd[i + 2:]


def _ytdlp_duration(url, cookies_args):
    """Return the duration of a single yt-dlp item in seconds, or None if unknown."""
    try:
        cmd = ['docker', 'exec', 'yt-dlp-web', 'yt-dlp', '--skip-download', '--no-playlist',
               '--print', 'duration', *cookies_args, url]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        retry = r.returncode and _yt_without_stale_cookies(cmd, r.stderr, 'yt-dlp duration probe')
        if retry:
            r = subprocess.run(retry, capture_output=True, text=True, timeout=60)
        first = (r.stdout or '').strip().splitlines()[:1]
        return float(first[0]) if first and first[0] not in ('NA', '') else None
    except Exception as e:
        logger.warning(f"yt-dlp duration probe failed: {e}")
        return None


@app.route('/api/download/ytdlp', methods=['POST'])
def download_ytdlp():
    """Download audio or video from any yt-dlp supported site.
    Body: { url, format, adult, short, kids, dest }

    dest "greatreads" (audio only, #76) answers 202 {job} at once; poll /api/download/ytdlp/<job>.

    Routing (paths from download_paths.json):
      audio + kids  → kids_music path if under 5 min, else kids_audio path
      audio         → music       path
      video + short + adult → adult_short + Stash scan
      video + adult → adult_video + Stash scan
      video + kids  → kids_video  path
      video         → video       path
    """
    data = request.get_json()
    if not data or 'url' not in data:
        return jsonify({'error': 'URL is required'}), 400

    url = data['url'].strip()
    if not url:
        return jsonify({'error': 'URL cannot be empty'}), 400

    fmt      = data.get('format', 'video').lower()
    dest     = str(data.get('dest') or '').lower()
    if dest:
        if dest != 'greatreads':
            return jsonify({'error': 'dest must be greatreads (or absent)'}), 400
        if fmt != 'audio':
            return jsonify({'error': 'dest greatreads needs format audio'}), 400
        return _gr_enqueue(url)
    is_adult = bool(data.get('adult', False))
    is_short = bool(data.get('short', False))
    is_kids  = bool(data.get('kids', False))

    paths = load_paths()['ytdlp']
    video_fmt = 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best'
    stash_scan_path = None

    # Use YouTube cookies if available (needed for age-restricted videos)
    _yt_cookies_args = _yt_cookie_args()

    if fmt == 'audio':
        dest_label, mount = paths['music'], '/music'
        if is_kids:
            # Kids audio: short tracks are songs, long ones are podcasts.
            # Unknown duration keeps the old behaviour (podcasts).
            duration = _ytdlp_duration(url, _yt_cookies_args)
            if duration is not None and duration < KIDS_MUSIC_MAX_SECONDS:
                dest_label = paths.get('kids_music', _PATHS_DEFAULT['ytdlp']['kids_music'])
                mount = '/kid-music'
            else:
                dest_label, mount = paths['kids_audio'], '/kid-podcasts'
        cmd = [
            'docker', 'exec', 'yt-dlp-web', 'yt-dlp',
            '--extract-audio', '--audio-format', 'mp3', '--audio-quality', '0',
            '--embed-thumbnail', '--add-metadata',
            '--no-part', '--no-continue', '--retries', '10',
            *_yt_cookies_args,
            '-o', f'{mount}/%(uploader)s/%(title)s.%(ext)s',
            url
        ]
    elif is_adult and is_short:
        dest_label = paths['adult_short']
        stash_scan_path = '/data/Videos/Short'
        cmd = [
            'docker', 'exec', 'yt-dlp-web', 'yt-dlp',
            '--format', video_fmt, '--merge-output-format', 'mp4',
            '--add-metadata', '--write-info-json',
            '--no-part', '--no-continue', '--retries', '10',
            *_yt_cookies_args,
            '-o', '/stash-shorts/%(id)s - %(title)s.%(ext)s',
            url
        ]
    elif is_adult:
        dest_label = paths['adult_video']
        stash_scan_path = '/data/Videos/Full'
        cmd = [
            'docker', 'exec', 'yt-dlp-web', 'yt-dlp',
            '--format', video_fmt, '--merge-output-format', 'mp4',
            '--add-metadata', '--write-info-json',
            '--no-part', '--no-continue', '--retries', '10',
            *_yt_cookies_args,
            '-o', '/stash-videos/%(id)s - %(title)s.%(ext)s',
            url
        ]
    elif is_kids:
        dest_label = paths['kids_video']
        cmd = [
            'docker', 'exec', 'yt-dlp-web', 'yt-dlp',
            '--format', video_fmt, '--merge-output-format', 'mp4',
            '--add-metadata', '--no-part', '--no-continue', '--retries', '10',
            *_yt_cookies_args,
            '-o', '/kid-videos/%(uploader)s/%(title)s.%(ext)s',
            url
        ]
    else:
        dest_label = paths['video']
        cmd = [
            'docker', 'exec', 'yt-dlp-web', 'yt-dlp',
            '--format', video_fmt, '--merge-output-format', 'mp4',
            '--add-metadata', '--no-part', '--no-continue', '--retries', '10',
            *_yt_cookies_args,
            '-o', '/media-videos/social/%(title)s.%(ext)s',
            url
        ]

    logger.info(f"yt-dlp: fmt={fmt} adult={is_adult} short={is_short} kids={is_kids} url={url}")

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        retry = result.returncode and _yt_without_stale_cookies(cmd, result.stderr or result.stdout, 'yt-dlp')
        if retry:
            result = subprocess.run(retry, capture_output=True, text=True, timeout=600)
        if result.returncode == 0:
            if stash_scan_path:
                def _stash_scan(path=stash_scan_path):
                    import time, requests as _req
                    time.sleep(2)
                    try:
                        _req.post(STASH_GRAPHQL_URL,
                            json={'query': f'mutation {{ metadataScan(input: {{ paths: ["{path}"] }}) }}'},
                            timeout=10)
                        _req.post(STASH_GRAPHQL_URL,
                            json={'query': 'mutation { metadataIdentify(input: { sources: [{ source: { stash_box_endpoint: "https://stashdb.org/graphql" } }], options: { setCoverImage: true } }) }'},
                            timeout=10)
                    except Exception as ex:
                        logger.warning(f"Stash scan/identify trigger failed: {ex}")
                threading.Thread(target=_stash_scan, daemon=True).start()
            return jsonify({'success': True, 'message': f'Download complete — saved to {dest_label}'})
        else:
            err = _cli_error(result.stderr or result.stdout) or 'Unknown error'
            logger.error(f"yt-dlp failed: {err}")
            return jsonify({'error': f'Download failed: {err}'}), 500
    except subprocess.TimeoutExpired:
        return jsonify({'error': 'Download timed out (max 10 minutes)'}), 500
    except Exception as e:
        logger.error(f"yt-dlp download error: {str(e)}")
        return jsonify({'error': str(e)}), 500

# ── gallery-dl → Stash metadata helpers ──────────────────────────────────────

def _gdl_fetch_metadata(url):
    """Fetch gallery-dl metadata for a URL without downloading any files."""
    try:
        r = subprocess.run(
            ['docker', 'exec', 'gallery-dl', 'gallery-dl', '--dump-json', url],
            capture_output=True, text=True, timeout=30
        )
        items = json.loads(r.stdout)
        for item in items:
            if isinstance(item, list) and len(item) >= 2 and isinstance(item[1], dict):
                return item[1]
    except Exception as e:
        logger.warning(f"gallery-dl metadata fetch failed: {e}")
    return {}

def _stash_gql(headers, query, variables=None):
    payload = {'query': query}
    if variables:
        payload['variables'] = variables
    r = requests.post('http://localhost:9999/graphql', json=payload, headers=headers, timeout=15)
    r.raise_for_status()
    return r.json().get('data', {})

def _stash_get_or_create_tag(headers, name):
    name_esc = name.replace('"', '\\"')
    data = _stash_gql(headers, f'{{ findTags(tag_filter: {{ name: {{ value: "{name_esc}", modifier: EQUALS }} }}) {{ tags {{ id }} }} }}')
    tags = data.get('findTags', {}).get('tags', [])
    if tags:
        return tags[0]['id']
    data = _stash_gql(headers, f'mutation {{ tagCreate(input: {{ name: "{name_esc}" }}) {{ id }} }}')
    return data.get('tagCreate', {}).get('id')

def _stash_get_or_create_performer(headers, name):
    name_esc = name.replace('"', '\\"')
    data = _stash_gql(headers, f'{{ findPerformers(filter: {{ q: "{name_esc}" }}) {{ performers {{ id name }} }} }}')
    for p in data.get('findPerformers', {}).get('performers', []):
        if p['name'].lower() == name.lower():
            return p['id']
    data = _stash_gql(headers, f'mutation {{ performerCreate(input: {{ name: "{name_esc}" }}) {{ id }} }}')
    return data.get('performerCreate', {}).get('id')

def _apply_stash_gallery_metadata(source_url, meta):
    """Scan → wait → apply gallery-dl metadata to matching Stash gallery/galleries."""
    api_key = os.environ.get('STASH_API_KEY', '')
    headers = {'Content-Type': 'application/json'}
    if api_key:
        headers['ApiKey'] = api_key

    try:
        # Trigger scan of Pictures directory
        _stash_gql(headers, 'mutation { metadataScan(input: { paths: ["/data/Pictures"] }) }')
        logger.info("Triggered Stash scan for Pictures")
    except Exception as e:
        logger.warning(f"Stash scan trigger failed: {e}")

    # Wait for scan to complete (poll job queue, up to 3 min)
    for _ in range(18):
        time.sleep(10)
        try:
            data = _stash_gql(headers, '{ jobQueue { id status description } }')
            active = [j for j in data.get('jobQueue', [])
                      if j.get('status') in ('READY', 'RUNNING') and 'scan' in j.get('description','').lower()]
            if not active:
                break
        except Exception:
            break

    try:
        tag_names  = [str(t) for t in meta.get('tags', [])]
        creator    = (meta.get('username') or (meta.get('user_profile') or {}).get('name') or '').strip()
        title      = (meta.get('title') or '').strip()
        date_str   = (meta.get('published') or meta.get('date') or '')
        date_str   = str(date_str)[:10]  # YYYY-MM-DD
        user_id    = str(meta.get('user', ''))
        service    = str(meta.get('service') or meta.get('subcategory') or meta.get('category') or '')
        category   = str(meta.get('category') or 'kemono')

        # Build the expected Stash path so we can filter precisely
        # gallery-dl saves to: /pictures/{category}/{service}/{user_id}/
        # Stash sees:           /data/Pictures/{category}/{service}/{user_id}/
        stash_path_fragment = '/'.join(filter(None, ['data', 'Pictures', category, service, user_id]))

        # Create/find tags
        tag_ids = []
        for t in tag_names:
            tid = _stash_get_or_create_tag(headers, t)
            if tid:
                tag_ids.append(tid)

        # Create/find performer
        performer_id = _stash_get_or_create_performer(headers, creator) if creator else None

        # Find gallery in Stash by path fragment
        frag_esc = stash_path_fragment.replace('"', '\\"')
        data = _stash_gql(headers, f'''{{
            findGalleries(filter: {{ q: "{frag_esc}" }}) {{
                galleries {{ id path title }}
            }}
        }}''')
        galleries = data.get('findGalleries', {}).get('galleries', [])

        if not galleries:
            # Fallback: search just by user_id
            uid_esc = user_id.replace('"', '\\"')
            data = _stash_gql(headers, f'{{ findGalleries(filter: {{ q: "{uid_esc}" }}) {{ galleries {{ id path title }} }} }}')
            galleries = data.get('findGalleries', {}).get('galleries', [])

        if not galleries:
            logger.warning(f"No Stash gallery found for path fragment '{stash_path_fragment}'")
            return

        for gallery in galleries:
            update_input = {'id': gallery['id'], 'url': source_url, 'tag_ids': tag_ids}
            if title and not gallery.get('title'):
                update_input['title'] = title
            if date_str and len(date_str) == 10:
                update_input['date'] = date_str
            if performer_id:
                update_input['performer_ids'] = [performer_id]

            _stash_gql(headers, '''
                mutation GalleryUpdate($input: GalleryUpdateInput!) {
                    galleryUpdate(input: $input) { id }
                }
            ''', variables={'input': update_input})

        logger.info(f"Applied Stash metadata: gallery_ids={[g['id'] for g in galleries]}, "
                    f"tags={tag_names}, performer={creator}, title={title!r}")

    except Exception as e:
        logger.error(f"Failed to apply Stash gallery metadata: {e}")


# ── Add to Stash from WebForge (#68, agent-bus thread 021) ───────────────────
# POST /api/download/stash queues a job and answers at once; one worker thread downloads
# through the yt-dlp-web / gallery-dl containers, scans only the new path, identifies scenes
# against StashDB, then applies what WebForge read off the page. Jobs live in memory.

STASH_DL_VIDEO_MOUNT = '/stash-downloads'          # yt-dlp-web: host other/Videos/Downloads
STASH_DL_VIDEO_STASH = '/data/Videos/Downloads'
STASH_DL_PICS_MOUNT = '/pictures/Downloads'         # gallery-dl: host other/Pictures/Downloads
STASH_DL_PICS_STASH = '/data/Pictures/Downloads'
STASHDB_ENDPOINT = 'https://stashdb.org/graphql'
_VIDEO_EXT = {'.mp4', '.m4v', '.mov', '.webm', '.mkv', '.avi', '.wmv', '.flv', '.ts'}
_IMAGE_EXT = {'.jpg', '.jpeg', '.png', '.gif', '.webp', '.avif', '.bmp', '.jfif'}
_DL_UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36'

_stash_jobs: dict = {}
_stash_jobs_lock = threading.Lock()
_stash_queue: queue.Queue = queue.Queue()


def _sj_set(job_id, **kw):
    with _stash_jobs_lock:
        _stash_jobs[job_id].update(kw, updated=int(time.time()))


def _safe_name(s: str, limit: int = 120) -> str:
    s = re.sub(r'[\x00-\x1f/\\:*?"<>|]+', ' ', str(s or ''))
    s = re.sub(r'\s+', ' ', s).strip(' .')
    return s[:limit].rstrip(' .')


def _stash_folder_name(meta: dict) -> str:
    """`<YYYY-MM-DD HHMM> - <performers> - <title>`, empty parts dropped."""
    parts = [datetime.now().strftime('%Y-%m-%d %H%M'),
             _safe_name(', '.join(str(p) for p in meta.get('performers') or []), 80),
             _safe_name(meta.get('title') or '', 120)]
    return ' - '.join(p for p in parts if p)


def _media_kind(url: str, page_url: str) -> str:
    """'video' or 'image' for a direct file: extension first, then Content-Type."""
    ext = os.path.splitext(urllib.parse.urlparse(url).path)[1].lower()
    if ext in _VIDEO_EXT:
        return 'video'
    if ext in _IMAGE_EXT:
        return 'image'
    try:
        r = requests.get(url, headers={'User-Agent': _DL_UA, 'Referer': page_url or url},
                         stream=True, timeout=20)
        ctype = r.headers.get('Content-Type', '')
        r.close()
        return 'video' if ctype.startswith('video/') else 'image'
    except requests.RequestException:
        return 'image'


def _cli_error(text: str) -> str:
    """The ERROR: lines of yt-dlp/gallery-dl output, else its tail (#78): a WARNING first
    line must not stand in for the cause."""
    text = (text or '').strip()
    errors = [ln.strip() for ln in text.splitlines() if re.match(r'\s*(\[[^\]]*\]\s*)?ERROR\b', ln, re.I)]
    return ('\n'.join(errors) if errors else text)[-600:]


def _run_tail(cmd: list, timeout: int) -> tuple[int, str, str]:
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout or '', _cli_error(r.stderr or r.stdout)


def _dl_video(url: str) -> str:
    """yt-dlp into Videos/Downloads (also handles direct video files). Returns the Stash path."""
    code, _, _ = _run_tail(['docker', 'exec', 'yt-dlp-web', 'test', '-d', STASH_DL_VIDEO_MOUNT], 15)
    if code != 0:
        raise RuntimeError(f'yt-dlp-web has no {STASH_DL_VIDEO_MOUNT} mount yet '
                           '(other/Videos/Downloads, docker repo); videos cannot be saved until it does')
    code, out, err = _run_tail([
        'docker', 'exec', 'yt-dlp-web', 'yt-dlp',
        '--format', 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best',
        '--merge-output-format', 'mp4', '--add-metadata', '--write-info-json',
        '--no-part', '--no-continue', '--retries', '10', '--no-playlist',
        '--no-simulate', '--print', 'after_move:filepath',
        '-o', f'{STASH_DL_VIDEO_MOUNT}/%(id)s - %(title).150B.%(ext)s', url], 3600)
    files = [ln for ln in out.splitlines() if ln.startswith(STASH_DL_VIDEO_MOUNT + '/')]
    if code != 0 or not files:
        raise RuntimeError(f'yt-dlp failed: {err}')
    return STASH_DL_VIDEO_STASH + files[-1][len(STASH_DL_VIDEO_MOUNT):]


def _write_into_gallery_dl(container_path: str, data: bytes):
    """gallery-dl owns the Pictures mount; write through it (the Dashboard mounts boston read-only)."""
    r = subprocess.run(['docker', 'exec', '-i', 'gallery-dl', 'python3', '-c',
                        'import os,sys; p=sys.argv[1]; os.makedirs(os.path.dirname(p), exist_ok=True); '
                        'open(p, "wb").write(sys.stdin.buffer.read())', container_path],
                       input=data, capture_output=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f'write failed: {r.stderr.decode(errors="replace")[-300:]}')


def _fetch_image(url: str, page_url: str) -> tuple[bytes, str]:
    r = requests.get(url, headers={'User-Agent': _DL_UA, 'Referer': page_url or url}, timeout=60)
    r.raise_for_status()
    ctype = r.headers.get('Content-Type', '').split(';')[0].strip()
    if ctype and not ctype.startswith('image/'):
        raise RuntimeError(f'{url} is {ctype}, not an image')
    ext = os.path.splitext(urllib.parse.urlparse(url).path)[1].lower()
    if ext not in _IMAGE_EXT:
        ext = {'image/jpeg': '.jpg', 'image/png': '.png', 'image/gif': '.gif', 'image/webp': '.webp',
               'image/avif': '.avif'}.get(ctype, '.jpg')
    return r.content, ext


def _dl_image(url: str, page_url: str) -> str:
    """One image straight into Pictures/Downloads. Returns the Stash path."""
    data, ext = _fetch_image(url, page_url)
    base = _safe_name(os.path.splitext(os.path.basename(urllib.parse.urlparse(url).path))[0], 80) or 'image'
    name = f'{datetime.now().strftime("%Y-%m-%d %H%M%S")} - {base}{ext}'
    _write_into_gallery_dl(f'{STASH_DL_PICS_MOUNT}/{name}', data)
    return f'{STASH_DL_PICS_STASH}/{name}'


def _dl_gallery(job_id: str, url: str, page_url: str, meta: dict) -> str:
    """gallery-dl into one folder; WebForge's image_urls when gallery-dl can't. Returns the Stash folder."""
    folder = _stash_folder_name(meta)
    target = f'{STASH_DL_PICS_MOUNT}/{folder}'
    code, out, err = _run_tail(['docker', 'exec', 'gallery-dl', 'gallery-dl', '--retries', '5',
                                '-D', target, url], 3600)
    # gallery-dl prints no paths when stdout isn't a terminal, so count what landed in the folder.
    _, n, _ = _run_tail(['docker', 'exec', 'gallery-dl', 'python3', '-c',
                         'import os,sys; d=sys.argv[1]; print(len(os.listdir(d)) if os.path.isdir(d) else 0)',
                         target], 30)
    n_files = int(n.strip() or 0)
    if n_files:   # a non-zero exit with files saved is a partial gallery, still worth keeping
        _sj_set(job_id, files=n_files, **({'note': f'gallery-dl exit {code}: {err[-160:]}'} if code else {}))
        return f'{STASH_DL_PICS_STASH}/{folder}'
    urls = [u for u in (meta.get('image_urls') or []) if isinstance(u, str) and u.startswith('http')]
    if not urls:
        raise RuntimeError(f'gallery-dl got nothing and WebForge sent no image_urls: {err}')
    _sj_set(job_id, note=f'gallery-dl could not: using the {len(urls)} image_urls from the page')
    saved = 0
    for i, u in enumerate(urls, 1):
        try:
            data, ext = _fetch_image(u, page_url)
            _write_into_gallery_dl(f'{target}/{i:03d}{ext}', data)
            saved += 1
        except Exception as ex:
            logger.warning(f'Add to Stash: image {u} failed: {ex}')
        _sj_set(job_id, progress=f'{i}/{len(urls)}')
    if not saved:
        raise RuntimeError(f'none of the {len(urls)} image_urls downloaded')
    _sj_set(job_id, files=saved)
    return f'{STASH_DL_PICS_STASH}/{folder}'


def _sgql(h: dict, query: str, variables: dict | None = None) -> dict:
    """Stash GraphQL that raises on GraphQL errors instead of returning None."""
    r = requests.post(STASH_GRAPHQL_URL, json={'query': query, 'variables': variables or {}}, headers=h, timeout=30)
    r.raise_for_status()
    j = r.json()
    if j.get('errors'):
        raise RuntimeError(f"Stash: {j['errors'][0].get('message')}")
    return j.get('data') or {}


def _stash_headers() -> dict:
    h = {'Content-Type': 'application/json'}
    if os.environ.get('STASH_API_KEY'):
        h['ApiKey'] = os.environ['STASH_API_KEY']
    return h


def _stash_wait_job(h: dict, job_id, limit_s: int = 900):
    """Wait until a Stash job leaves the queue."""
    end = time.time() + limit_s
    while time.time() < end:
        time.sleep(3)
        q = _sgql(h, '{ jobQueue { id } }').get('jobQueue') or []
        if not any(str(j.get('id')) == str(job_id) for j in q):
            return
    raise RuntimeError(f'Stash job {job_id} still running after {limit_s}s')


def _stash_find(h: dict, kind: str, path: str):
    q = {'scene': ('findScenes', 'scene_filter', 'scenes'),
         'image': ('findImages', 'image_filter', 'images'),
         'gallery': ('findGalleries', 'gallery_filter', 'galleries')}[kind]
    data = _sgql(h, f'query($p: String!) {{ {q[0]}({q[1]}: {{ path: {{ value: $p, modifier: EQUALS }} }}) '
                         f'{{ {q[2]} {{ id title date urls studio {{ id }} performers {{ id }} tags {{ id }} }} }} }}',
                      {'p': path})
    items = (data.get(q[0]) or {}).get(q[2]) or []
    return items[0] if items else None


def _stash_get_or_create_studio(h: dict, name: str, site: str | None):
    data = _sgql(h, 'query($n: String!) { findStudios(studio_filter: { name: { value: $n, modifier: EQUALS } }) '
                         '{ studios { id } } }', {'n': name})
    found = (data.get('findStudios') or {}).get('studios') or []
    if found:
        return found[0]['id']
    inp = {'name': name}
    if site:
        inp['urls'] = [site if site.startswith('http') else f'https://{site}']
    return (_sgql(h, 'mutation($i: StudioCreateInput!) { studioCreate(input: $i) { id } }',
                       {'i': inp}).get('studioCreate') or {}).get('id')


def _stash_apply_meta(h: dict, kind: str, obj: dict, page_url: str, meta: dict):
    """Add what WebForge read. URLs, performers and tags are merged; title, date and studio only
    fill what StashDB identify left empty (a StashDB match is the better source)."""
    inp = {'id': obj['id']}
    urls = list(obj.get('urls') or [])
    if page_url and page_url not in urls:
        urls.append(page_url)
    inp['urls'] = urls
    if meta.get('title') and not obj.get('title'):
        inp['title'] = str(meta['title'])[:500]
    d = str(meta.get('date') or '')[:10]
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', d) and not obj.get('date'):
        inp['date'] = d
    studio = str(meta.get('studio') or meta.get('site') or '').strip()
    if studio and not obj.get('studio'):
        sid = _stash_get_or_create_studio(h, studio, meta.get('site'))
        if sid:
            inp['studio_id'] = sid
    perf = {p['id'] for p in obj.get('performers') or []}
    for name in meta.get('performers') or []:
        if str(name).strip():
            pid = _stash_get_or_create_performer(h, str(name).strip())
            if pid:
                perf.add(pid)
    inp['performer_ids'] = sorted(perf)
    tags = {t['id'] for t in obj.get('tags') or []}
    for name in meta.get('tags') or []:
        if str(name).strip():
            tid = _stash_get_or_create_tag(h, str(name).strip())
            if tid:
                tags.add(tid)
    inp['tag_ids'] = sorted(tags)
    mut = {'scene': ('sceneUpdate', 'SceneUpdateInput'), 'image': ('imageUpdate', 'ImageUpdateInput'),
           'gallery': ('galleryUpdate', 'GalleryUpdateInput')}[kind]
    _sgql(h, f'mutation($i: {mut[1]}!) {{ {mut[0]}(input: $i) {{ id }} }}', {'i': inp})


def _stash_job_run(job_id: str, req: dict):
    kind, url, page_url, meta = req['kind'], req['url'], req.get('page_url') or '', req.get('meta') or {}
    _sj_set(job_id, state='downloading')
    if kind == 'media':
        kind = _media_kind(url, page_url)
    if kind == 'video':
        path, stash_kind = _dl_video(url), 'scene'
    elif kind == 'image':
        path, stash_kind = _dl_image(url, page_url), 'image'
    else:
        path, stash_kind = _dl_gallery(job_id, url, page_url, meta), 'gallery'
    _sj_set(job_id, state='scanning', path=path)

    h = _stash_headers()
    scan = _sgql(h, 'mutation($p: [String!]) { metadataScan(input: { paths: $p, scanGenerateThumbnails: true, '
                         'scanGeneratePhashes: true }) }', {'p': [path]}).get('metadataScan')
    _stash_wait_job(h, scan)
    obj = _stash_find(h, stash_kind, path)
    if not obj:
        raise RuntimeError(f'saved to {path}, but Stash found no {stash_kind} there after the scan')
    if stash_kind == 'scene':
        ident = _sgql(h, 'mutation($s: [ID!], $e: String!) { metadataIdentify(input: { sceneIDs: $s, '
                              'sources: [{ source: { stash_box_endpoint: $e } }], options: { setCoverImage: true } }) }',
                           {'s': [obj['id']], 'e': STASHDB_ENDPOINT}).get('metadataIdentify')
        try:
            _stash_wait_job(h, ident, 300)
        except RuntimeError as ex:
            logger.warning(f'Add to Stash: {ex}')
        obj = _stash_find(h, 'scene', path) or obj
    _sj_set(job_id, state='tagging', stash={'type': stash_kind, 'id': obj['id']})
    _stash_apply_meta(h, stash_kind, obj, page_url, meta)
    _sj_set(job_id, state='done')


def _stash_worker():
    while True:
        job_id, req = _stash_queue.get()
        try:
            _stash_job_run(job_id, req)
            logger.info(f'Add to Stash {job_id}: done ({_stash_jobs[job_id].get("path")})')
        except Exception as ex:
            logger.error(f'Add to Stash {job_id} failed: {ex}')
            _sj_set(job_id, state='failed', error=str(ex)[:600])
        finally:
            with _stash_jobs_lock:   # forget finished jobs after a day
                cutoff = time.time() - 86400
                for k in [k for k, j in _stash_jobs.items()
                          if j['updated'] < cutoff and j['state'] in ('done', 'failed')]:
                    del _stash_jobs[k]


threading.Thread(target=_stash_worker, daemon=True, name='add-to-stash').start()


@app.route('/api/download/stash', methods=['POST'])
def download_to_stash():
    """WebForge's Add to Stash (#68). Body per agent-bus thread 021; answers at once with a job id."""
    data = request.get_json(silent=True) or {}
    kind = str(data.get('kind') or '').lower()
    url = str(data.get('url') or '').strip()
    meta = data.get('meta') if isinstance(data.get('meta'), dict) else {}
    if kind not in ('media', 'video', 'gallery'):
        return jsonify({'ok': False, 'error': 'kind must be media, video or gallery'}), 400
    if not re.match(r'https?://', url):
        return jsonify({'ok': False, 'error': 'url must be http(s)'}), 400
    for k in ('performers', 'tags', 'image_urls'):
        if not isinstance(meta.get(k) or [], list):
            return jsonify({'ok': False, 'error': f'meta.{k} must be a list'}), 400
    job_id = uuid.uuid4().hex[:12]
    now = int(time.time())
    with _stash_jobs_lock:
        _stash_jobs[job_id] = {'job': job_id, 'kind': kind, 'url': url, 'state': 'queued', 'error': None,
                               'path': None, 'stash': None, 'created': now, 'updated': now}
    _stash_queue.put((job_id, {'kind': kind, 'url': url, 'page_url': str(data.get('page_url') or ''),
                               'meta': meta}))
    logger.info(f'Add to Stash {job_id}: queued {kind} {url}')
    return jsonify({'ok': True, 'job': job_id}), 202


@app.route('/api/download/stash/<job_id>')
def download_to_stash_status(job_id):
    with _stash_jobs_lock:
        job = dict(_stash_jobs.get(job_id) or {})
    if not job:
        return jsonify({'ok': False, 'error': 'unknown job (finished over a day ago, or the Dashboard restarted)'}), 404
    return jsonify({'ok': True, **job})


# ── Audio → GreatReads (#76, agent-bus thread 028) ───────────────────────────
# POST /api/download/ytdlp with dest "greatreads" queues a job on its own worker (a long
# Stash video never holds up a track): yt-dlp extracts an MP3 into music/Youtube, then
# GreatReads' ambient-track import names and registers it. Jobs share the Stash job store.

GR_AUDIO_MOUNT = '/music'                           # yt-dlp-web: host /mnt/boston/media/music
GR_AUDIO_MEDIA = '/media/music'                     # the same folder inside GreatReads
GR_AMBIENT_URL = 'http://100.69.184.113:8092/api/ambient/tracks'
_gr_queue: queue.Queue = queue.Queue()


def _gr_job_run(job_id: str, url: str):
    _sj_set(job_id, state='downloading')
    cmd = ['docker', 'exec', 'yt-dlp-web', 'yt-dlp',
           '--extract-audio', '--audio-format', 'mp3', '--audio-quality', '0',
           '--embed-thumbnail', '--add-metadata',
           '--no-part', '--no-continue', '--retries', '10', '--no-playlist', *_yt_cookie_args(),
           '--no-simulate', '--print', 'after_move:GR\t%(filepath)s\t%(title)s',
           '-o', f'{GR_AUDIO_MOUNT}/Youtube/%(uploader).80B/%(title).150B.%(ext)s', url]
    code, out, err = _run_tail(cmd, 3 * 3600)
    retry = code and _yt_without_stale_cookies(cmd, err, f'Audio to GreatReads {job_id}')
    if retry:
        code, out, err = _run_tail(retry, 3 * 3600)
    lines = [ln.split('\t', 2) for ln in out.splitlines() if ln.startswith('GR\t')]
    if code != 0 or not lines or not lines[-1][1].startswith(GR_AUDIO_MOUNT + '/'):
        raise RuntimeError(f'yt-dlp failed: {err}')
    _, filepath, title = lines[-1]
    path = GR_AUDIO_MEDIA + filepath[len(GR_AUDIO_MOUNT):]
    _sj_set(job_id, state='importing', path=path)
    try:
        r = requests.post(GR_AMBIENT_URL, json={'path': path, 'source_title': title, 'source_url': url}, timeout=30)
    except requests.RequestException as ex:
        raise RuntimeError(f'saved to {path}, but GreatReads did not answer: {ex}')
    body = r.json() if r.headers.get('Content-Type', '').startswith('application/json') else {}
    if r.status_code != 200:
        raise RuntimeError(f'saved to {path}, but GreatReads refused it: {body.get("detail") or r.text[:300]}')
    _sj_set(job_id, state='done', title=body.get('name'), track_id=body.get('id'))


def _gr_worker():
    while True:
        job_id, url = _gr_queue.get()
        try:
            _gr_job_run(job_id, url)
            logger.info(f'Audio to GreatReads {job_id}: done ({_stash_jobs[job_id].get("path")})')
        except Exception as ex:
            logger.error(f'Audio to GreatReads {job_id} failed: {ex}')
            _sj_set(job_id, state='failed', error=str(ex)[:600])


threading.Thread(target=_gr_worker, daemon=True, name='audio-to-greatreads').start()


def _gr_enqueue(url: str):
    if not re.match(r'https?://', url):
        return jsonify({'ok': False, 'error': 'url must be http(s)'}), 400
    job_id = uuid.uuid4().hex[:12]
    now = int(time.time())
    with _stash_jobs_lock:
        _stash_jobs[job_id] = {'job': job_id, 'kind': 'greatreads', 'url': url, 'state': 'queued', 'error': None,
                               'title': None, 'track_id': None, 'path': None, 'created': now, 'updated': now}
    _gr_queue.put((job_id, url))
    logger.info(f'Audio to GreatReads {job_id}: queued {url}')
    return jsonify({'ok': True, 'job': job_id}), 202


@app.route('/api/download/ytdlp/<job_id>')
def download_ytdlp_status(job_id):
    with _stash_jobs_lock:
        job = dict(_stash_jobs.get(job_id) or {})
    if job.get('kind') != 'greatreads':
        return jsonify({'ok': False, 'error': 'unknown job (finished over a day ago, or the Dashboard restarted)'}), 404
    return jsonify({'ok': True, **job})


@app.route('/api/download/gallery', methods=['POST'])
def download_gallery():
    """Download images/galleries from any gallery-dl supported site."""
    data = request.get_json()
    if not data or 'url' not in data:
        return jsonify({'error': 'URL is required'}), 400

    url = data['url'].strip()
    if not url:
        return jsonify({'error': 'URL cannot be empty'}), 400

    is_adult = bool(data.get('adult', False))
    paths    = load_paths()['gallery']
    dest       = '/pictures' if is_adult else '/library-images'
    dest_label = paths['adult'] if is_adult else paths['library']

    # Fetch metadata before download (fast, ~2s) — only used for Stash tagging
    meta = _gdl_fetch_metadata(url) if is_adult else {}

    logger.info(f"Starting gallery-dl download: {url} (adult={is_adult})")

    cmd = [
        'docker', 'exec', 'gallery-dl', 'gallery-dl',
        '--destination', dest,
        '--retries', '5',
        url
    ]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)

        if result.returncode == 0:
            logger.info(f"gallery-dl download complete: {url}")
            if is_adult:
                # Fire metadata pipeline in background (scan + tag + performer)
                threading.Thread(
                    target=_apply_stash_gallery_metadata,
                    args=(url, meta),
                    daemon=True
                ).start()
            return jsonify({'success': True, 'message': f'Gallery download complete — images saved to {dest_label}'})
        else:
            err = _cli_error(result.stderr or result.stdout) or 'Unknown error'
            logger.error(f"gallery-dl failed: {err}")
            return jsonify({'error': f'Download failed: {err[:300]}'}), 500

    except subprocess.TimeoutExpired:
        return jsonify({'error': 'Download timed out (max 10 minutes)'}), 500
    except Exception as e:
        logger.error(f"Error in gallery-dl download: {str(e)}")
        return jsonify({'error': str(e)}), 500

def _delayed_self_command(cmd, delay=1.0):
    """Run a command after a delay in a background thread (fire-and-forget)."""
    def run():
        import time
        time.sleep(delay)
        logger.info(f"Executing delayed self-command: {' '.join(cmd)}")
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    t = threading.Thread(target=run, daemon=True)
    t.start()

@app.route('/api/self/restart', methods=['POST'])
def self_restart():
    """Restart the dashboard container itself. Returns immediately, then restarts."""
    logger.info("Self-restart requested")
    _delayed_self_command(['docker', 'restart', 'dashboard'], delay=0.5)
    return jsonify({'success': True, 'message': 'Dashboard is restarting...'})

@app.route('/api/self/recreate', methods=['POST'])
def self_recreate():
    """Recreate the dashboard container itself via a sibling container.

    We can't run 'docker compose up --force-recreate' from inside the container
    being recreated — Docker kills us before starting the replacement. Instead,
    spin up a short-lived sibling container that performs the recreate for us.
    """
    logger.info("Self-recreate requested — spawning sibling recreator container")

    def run():
        import time
        time.sleep(0.5)
        # Clean up any leftover recreator
        subprocess.run(['docker', 'rm', '-f', 'dashboard-recreator'],
                       capture_output=True, timeout=5)
        # Spawn a detached sibling container that does the actual recreate.
        # It shares the docker socket and has the dashboard source mounted.
        subprocess.Popen([
            'docker', 'run', '--rm', '-d',
            '--name', 'dashboard-recreator',
            '-v', '/var/run/docker.sock:/var/run/docker.sock',
            '-v', '/home/brandon/projects/Dashboard:/workspace',
            '-w', '/workspace',
            'dashboard-dashboard',
            'sh', '-c', 'sleep 1 && docker compose up -d --force-recreate --build dashboard'
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return jsonify({'success': True, 'message': 'Dashboard is recreating...'})

@app.route('/api/health', methods=['GET'])
def health():
    """Health check endpoint."""
    return jsonify({'status': 'ok'})

# --- Bookmarks Feature ---
BOOKMARKS_FILE = os.path.join(os.path.dirname(__file__), 'data', 'bookmarks.json')

def _ensure_bookmarks_dir():
    os.makedirs(os.path.dirname(BOOKMARKS_FILE), exist_ok=True)

def _load_bookmarks():
    _ensure_bookmarks_dir()
    if not os.path.exists(BOOKMARKS_FILE):
        return []
    with open(BOOKMARKS_FILE, 'r') as f:
        return json.load(f)

def _save_bookmarks(bookmarks):
    _ensure_bookmarks_dir()
    with open(BOOKMARKS_FILE, 'w') as f:
        json.dump(bookmarks, f, indent=2)

@app.route('/api/bookmarks', methods=['GET'])
def get_bookmarks():
    """Get all bookmarks."""
    return jsonify(_load_bookmarks())

@app.route('/api/bookmarks', methods=['POST'])
def add_bookmark():
    """Add a new bookmark or folder."""
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Request body required'}), 400

    bookmark = {
        'id': str(uuid.uuid4()),
        'name': data.get('name', 'Untitled'),
        'url': data.get('url', ''),
        'type': data.get('type', 'bookmark'),  # 'bookmark' or 'folder'
        'parent_id': data.get('parent_id', None),
        'created': datetime.now().isoformat(),
    }

    bookmarks = _load_bookmarks()
    bookmarks.append(bookmark)
    _save_bookmarks(bookmarks)
    return jsonify(bookmark), 201

@app.route('/api/bookmarks/<bookmark_id>', methods=['PUT'])
def update_bookmark(bookmark_id):
    """Update a bookmark."""
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Request body required'}), 400

    bookmarks = _load_bookmarks()
    for bm in bookmarks:
        if bm['id'] == bookmark_id:
            bm['name'] = data.get('name', bm['name'])
            bm['url'] = data.get('url', bm['url'])
            bm['parent_id'] = data.get('parent_id', bm.get('parent_id'))
            _save_bookmarks(bookmarks)
            return jsonify(bm)
    return jsonify({'error': 'Bookmark not found'}), 404

@app.route('/api/bookmarks/<bookmark_id>', methods=['DELETE'])
def delete_bookmark(bookmark_id):
    """Delete a bookmark and any children (if folder)."""
    bookmarks = _load_bookmarks()

    # Collect IDs to delete (the target + all descendants)
    def collect_ids(parent_id):
        ids = {parent_id}
        for bm in bookmarks:
            if bm.get('parent_id') == parent_id:
                ids |= collect_ids(bm['id'])
        return ids

    ids_to_delete = collect_ids(bookmark_id)
    new_bookmarks = [bm for bm in bookmarks if bm['id'] not in ids_to_delete]

    if len(new_bookmarks) == len(bookmarks):
        return jsonify({'error': 'Bookmark not found'}), 404

    _save_bookmarks(new_bookmarks)
    return jsonify({'success': True, 'deleted': len(bookmarks) - len(new_bookmarks)})

@app.route('/')
def index():
    """Serve the main dashboard page."""
    return send_from_directory('static', 'index.html')

@app.route('/bookmarks')
def bookmarks_page():
    """Serve the bookmarks page."""
    return send_from_directory('static', 'bookmarks.html')

@app.route('/server-health')
def server_health_page():
    """Serve the Server Health page."""
    return send_from_directory('static', 'infra.html')

@app.route('/gallery-dl.html')
@app.route('/gallery-dl')
def gallery_dl_page():
    """Serve the Gallery-DL site browser page."""
    return send_from_directory('static', 'gallery-dl.html')

@app.route('/yt-dlp.html')
@app.route('/yt-dlp')
def yt_dlp_page():
    """Serve the YT-DLP site browser page."""
    return send_from_directory('static', 'yt-dlp.html')

@app.route('/api/infra/status')
def infra_status():
    """Return the latest cached infrastructure snapshot."""
    with _status_lock:
        snap = dict(_latest_status)
    if not snap:
        return jsonify({'error': 'collecting', 'overall': 'unknown'}), 202
    return jsonify(snap)


@app.route('/api/infra/extended')
def infra_extended():
    """Return heavier infrastructure checks (git, automation, disks, network, docker, host config)."""
    with _extended_lock:
        snap = dict(_latest_extended)
    if not snap:
        # Fall back to on-demand collection if startup race occurs.
        try:
            snap = _collect_extended()
        except Exception as ex:
            return jsonify({'error': str(ex), 'overall': 'unknown'}), 500

    # Always refresh git repo status live so UI reflects commits/changes quickly.
    try:
        snap['repos'] = _read_git_repos()
        snap['ts'] = int(time.time())
        snap['overall'] = _overall_from_sections(snap)
    except Exception as ex:
        logger.warning(f'Live repo refresh failed: {ex}')
    return jsonify(snap)


# Dagu status codes (core.Status) -> label / severity
_DAGU_STATUS = {
    0: ('not started', 'warn'),
    1: ('running', 'ok'),
    2: ('failed', 'crit'),
    3: ('aborted', 'warn'),
    4: ('succeeded', 'ok'),
    5: ('queued', 'ok'),
    6: ('partial success', 'warn'),
    7: ('waiting', 'ok'),
    8: ('rejected', 'crit'),
}


def _dagu_top_level(text, key):
    """Pull a top-level scalar out of a DAG yaml without a yaml dependency."""
    m = re.search(rf'^{key}:\s*(.+?)\s*$', text, re.M)
    if not m:
        return None
    return m.group(1).strip().strip('"\'') or None


def _dagu_latest_run(name):
    """Return the last line of the newest status.jsonl for a DAG, or None."""
    runs_dir = os.path.join(DAGU_HOME, 'data', 'dag-runs', name, 'dag-runs')
    status_file = None
    try:
        with open(os.path.join(runs_dir, '.dagrun.latest')) as f:
            rel = json.load(f).get('statusFile')
        if rel:
            status_file = os.path.join(runs_dir, rel)
    except Exception:
        pass
    if not status_file or not os.path.isfile(status_file):
        # Run dirs are named dag-run_YYYYMMDD_HHMMSSZ_<id>, so name order is time order
        found = sorted(glob.glob(os.path.join(runs_dir, '*', '*', '*', 'dag-run_*', '*', 'status.jsonl')),
                       key=lambda p: (os.path.basename(os.path.dirname(os.path.dirname(p))),
                                      os.path.basename(os.path.dirname(p))))
        if not found:
            return None
        status_file = found[-1]
    try:
        with open(status_file) as f:
            lines = [ln for ln in f.read().splitlines() if ln.strip()]
        return json.loads(lines[-1]) if lines else None
    except Exception as ex:
        logger.warning(f'Dagu status read failed for {name}: {ex}')
        return None


def _dagu_parse_time(value):
    if not value or str(value).startswith('0001-'):
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


@app.route('/api/dagu/status')
def dagu_status():
    """Per-job Dagu status: schedule, last run, duration, result, log link.

    Reads DAG definitions and run history straight from the Dagu repo (mounted
    read-only), so no Dagu API credentials are needed; the unauthenticated
    health endpoint covers reachability. A job whose last scheduled fire time
    has passed with no run since is reported as missed -- that is how a DAG
    Dagu refused to load shows up, since its errors are only in Dagu's log.
    """
    health = {'reachable': False, 'version': None}
    try:
        resp = requests.get(f'{DAGU_API_URL}/api/v1/health', timeout=5)
        resp.raise_for_status()
        body = resp.json()
        health = {'reachable': body.get('status') == 'healthy', 'version': body.get('version')}
    except Exception as ex:
        logger.warning(f'Dagu health probe failed: {ex}')

    jobs = []
    for path in sorted(glob.glob(os.path.join(DAGU_HOME, 'dags', '*.y*ml'))):
        try:
            with open(path) as f:
                text = f.read()
        except Exception:
            continue
        file_name = os.path.splitext(os.path.basename(path))[0]
        name = _dagu_top_level(text, 'name') or file_name
        schedule = _dagu_top_level(text, 'schedule')
        now = datetime.now(DAGU_TZ)
        expected = None
        job = {
            'name': name,
            'description': _dagu_top_level(text, 'description'),
            'schedule': schedule,
            'next_run': None,
            'last_run': None,
            'duration_s': None,
            'status': 'never run',
            'overall': 'ok',
            'url': f'{DAGU_URL}/dags/{file_name}',
        }
        if schedule:
            try:
                job['next_run'] = croniter(schedule, now).get_next(datetime).isoformat()
                # Last fire time at least 2 min ago, so a run just starting is not flagged
                expected = croniter(schedule, now - timedelta(minutes=2)).get_prev(datetime)
            except Exception:
                pass

        run = _dagu_latest_run(name)
        if run:
            label, sev = _DAGU_STATUS.get(run.get('status'), ('unknown', 'warn'))
            started = _dagu_parse_time(run.get('startedAt'))
            finished = _dagu_parse_time(run.get('finishedAt'))
            job['status'] = label
            job['overall'] = sev
            job['last_run'] = started.isoformat() if started else None
            if started and finished:
                job['duration_s'] = max(0, int((finished - started).total_seconds()))
            if run.get('dagRunId'):
                job['url'] = f"{DAGU_URL}/dag-runs/{name}/{run['dagRunId']}"

        if expected:
            last = _dagu_parse_time(run.get('scheduleTime') or run.get('startedAt')) if run else None
            added = datetime.fromtimestamp(os.path.getmtime(path), DAGU_TZ)
            if (last and last < expected - timedelta(seconds=60)) or (not last and added < expected):
                job['status'] = 'missed scheduled run'
                job['missed_at'] = expected.isoformat()
                job['overall'] = 'crit'
        jobs.append(job)

    failed = sum(1 for j in jobs if j['overall'] == 'crit')
    if not health['reachable']:
        overall = 'crit'
    elif failed or any(j['overall'] == 'warn' for j in jobs):
        overall = 'crit' if failed else 'warn'
    else:
        overall = 'ok'
    return jsonify({
        'status': 'ok' if health['reachable'] else 'error',
        'overall': overall,
        'reachable': health['reachable'],
        'version': health['version'],
        'url': DAGU_URL,
        'message': f'{len(jobs)} jobs, {failed} failed or missed' if health['reachable'] else 'Dagu unreachable',
        'jobs': jobs,
    })

@app.route('/api/infra/history')
def infra_history():
    """Return time-series metrics from SQLite for chart rendering."""
    hours = int(request.args.get('hours', 24))
    since = int(time.time()) - hours * 3600
    try:
        con = sqlite3.connect(DB_PATH)
        rows = con.execute(
            'SELECT ts, cpu_pct, ram_used_mb, ram_total_mb, '
            '       swap_used_mb, swap_total_mb, docker_disk_pct, nas_disk_pct '
            'FROM metrics WHERE ts >= ? ORDER BY ts',
            (since,)
        ).fetchall()
        con.close()
    except Exception as ex:
        return jsonify({'error': str(ex)}), 500
    return jsonify([{
        'ts':             r[0],
        'cpu_pct':        r[1],
        'ram_pct':        int(r[2] / r[3] * 100) if r[3] else 0,
        'swap_pct':       int(r[4] / r[5] * 100) if r[5] else 0,
        'docker_disk_pct': r[6],
        'nas_disk_pct':   r[7],
    } for r in rows])

# ── Fileshare ─────────────────────────────────────────────────────────────────
FILESHARE_NET = 'fileshare-net'
CF_TUNNEL_TOKEN = os.environ.get('CF_TUNNEL_TOKEN', '').strip()
CF_TUNNEL_HOSTNAME = os.environ.get('CF_TUNNEL_HOSTNAME', '').strip()


def _get_tunnel_url():
    """Return the tunnel URL — stable hostname if using a named tunnel, else scrape logs."""
    if CF_TUNNEL_TOKEN and CF_TUNNEL_HOSTNAME:
        return f'https://{CF_TUNNEL_HOSTNAME}'
    try:
        logs = subprocess.run(
            ['docker', 'logs', 'fileshare-cloudflared'],
            capture_output=True, text=True, timeout=5
        )
        match = re.search(r'https://[a-z0-9-]+\.trycloudflare\.com', logs.stdout + logs.stderr)
        return match.group(0) if match else None
    except Exception:
        return None


def _stop_fileshare():
    """Remove fileshare containers and network (best-effort)."""
    subprocess.run(['docker', 'rm', '-f', 'fileshare-miniserve', 'fileshare-cloudflared'],
                   capture_output=True, timeout=15)
    subprocess.run(['docker', 'network', 'rm', FILESHARE_NET], capture_output=True, timeout=10)


@app.route('/api/browse')
def browse():
    """List directory entries for the file browser."""
    path = request.args.get('path', '/').rstrip('/') or '/'
    try:
        entries = []
        with os.scandir(path) as it:
            for e in sorted(it, key=lambda x: (not x.is_dir(follow_symlinks=False), x.name.lower())):
                try:
                    size = e.stat().st_size if e.is_file(follow_symlinks=False) else None
                except OSError:
                    size = None
                entries.append({
                    'name':   e.name,
                    'path':   os.path.join(path, e.name),
                    'is_dir': e.is_dir(follow_symlinks=False),
                    'size':   size,
                })
        parent = os.path.dirname(path) if path != '/' else None
        return jsonify({'path': path, 'parent': parent, 'entries': entries})
    except PermissionError:
        return jsonify({'error': 'Permission denied'}), 403
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ── Media conversion (ffmpeg, run inside the yt-dlp-web image) ────────────────
# The dashboard container has the media mounted read-only and no ffmpeg, so —
# exactly like the yt-dlp downloads — conversion runs in a throwaway container
# spun from the yt-dlp-web image (ffmpeg 6.x). Each job mounts the source file's
# folder read-only and the chosen output folder read-write, as uid 1000 so the
# output is owned by brandon.

CONVERT_IMAGE = 'yt-dlp-web:local'
CONVERT_USER  = '1000:1000'

_AUDIO_EXTS = {'m4b', 'm4a', 'mp3', 'aac', 'flac', 'wav', 'ogg', 'opus', 'wma',
               'aiff', 'aif', 'ape', 'mka', 'wv', 'mp2'}
_VIDEO_EXTS = {'mp4', 'mkv', 'avi', 'mov', 'webm', 'wmv', 'flv', 'm4v', 'ts',
               'mpg', 'mpeg', '3gp', 'ogv'}

# Output formats offered for each input category (source ext is removed below).
_CONVERT_AUDIO_OUT = ['mp3', 'm4a', 'aac', 'flac', 'wav', 'ogg', 'opus']
_CONVERT_VIDEO_OUT = ['mp4', 'mkv', 'webm', 'mp3', 'm4a', 'aac']

# ffmpeg encoder args per output format ('-map_metadata 0' is added separately).
_FFMPEG_ARGS = {
    'mp3':  ['-vn', '-c:a', 'libmp3lame', '-q:a', '2', '-id3v2_version', '3'],
    'm4a':  ['-vn', '-c:a', 'aac', '-b:a', '256k'],
    'aac':  ['-vn', '-c:a', 'aac', '-b:a', '256k'],
    'flac': ['-vn', '-c:a', 'flac'],
    'wav':  ['-vn', '-c:a', 'pcm_s16le'],
    'ogg':  ['-vn', '-c:a', 'libvorbis', '-q:a', '5'],
    'opus': ['-vn', '-c:a', 'libopus', '-b:a', '160k'],
    'mp4':  ['-c:v', 'libx264', '-preset', 'veryfast', '-crf', '20', '-c:a', 'aac', '-b:a', '192k'],
    'mkv':  ['-c:v', 'libx264', '-preset', 'veryfast', '-crf', '20', '-c:a', 'aac', '-b:a', '192k'],
    'webm': ['-c:v', 'libvpx-vp9', '-crf', '32', '-b:v', '0', '-c:a', 'libopus'],
}

_convert_jobs = {}
_convert_lock = threading.Lock()


def _convert_targets(ext):
    """Allowed output formats for a given source extension."""
    ext = ext.lower().lstrip('.')
    if ext in _AUDIO_EXTS:
        opts = _CONVERT_AUDIO_OUT
    elif ext in _VIDEO_EXTS:
        opts = _CONVERT_VIDEO_OUT
    else:
        return []
    return [f for f in opts if f != ext]


@app.route('/api/convert/targets')
def convert_targets():
    """Given a source extension, return the formats it can be converted to."""
    ext = request.args.get('ext', '').lower().lstrip('.')
    return jsonify({'ext': ext, 'targets': _convert_targets(ext)})


def _run_convert_job(job_id):
    """Background worker: convert each file in the job sequentially via ffmpeg."""
    job = _convert_jobs[job_id]
    out_dir  = job['output_dir']
    out_fmt  = job['format']
    enc_args = _FFMPEG_ARGS[out_fmt]

    for item in job['files']:
        src = item['src']
        with _convert_lock:
            item['status'] = 'converting'
            job['current'] = item['name']

        src_dir  = os.path.dirname(src)
        src_name = os.path.basename(src)
        out_name = f"{os.path.splitext(src_name)[0]}.{out_fmt}"
        out_path = os.path.join(out_dir, out_name)

        # Don't clobber an existing output — skip it instead.
        if os.path.exists(out_path):
            with _convert_lock:
                item['status'] = 'skipped'
                item['output'] = out_path
            continue

        cmd = [
            'docker', 'run', '--rm', '--user', CONVERT_USER, '--entrypoint', 'ffmpeg',
            '-v', f'{src_dir}:/in:ro',
            '-v', f'{out_dir}:/out',
            CONVERT_IMAGE,
            '-hide_banner', '-y', '-i', f'/in/{src_name}',
            '-map_metadata', '0', *enc_args, f'/out/{out_name}',
        ]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=7200)
            if result.returncode == 0:
                with _convert_lock:
                    item['status'] = 'done'
                    item['output'] = out_path
            else:
                lines = (result.stderr or result.stdout or 'Unknown error').strip().splitlines()
                with _convert_lock:
                    item['status'] = 'error'
                    item['error']  = lines[-1] if lines else 'Conversion failed'
                logger.error(f"convert {job_id}: failed for {src}: {item['error']}")
        except subprocess.TimeoutExpired:
            with _convert_lock:
                item['status'] = 'error'
                item['error']  = 'Timed out (max 2h)'
        except Exception as e:
            with _convert_lock:
                item['status'] = 'error'
                item['error']  = str(e)
            logger.error(f"convert {job_id}: error for {src}: {e}")

    with _convert_lock:
        job['status']  = 'done'
        job['current'] = None
    logger.info(f"convert {job_id}: finished")


@app.route('/api/convert/start', methods=['POST'])
def convert_start():
    """Start a media conversion job.

    Body: { files: [host paths], format: 'mp3', output_dir: '/host/folder' }
    All files must share one source extension that supports the target format.
    Returns { job_id } immediately; poll /api/convert/status?id=<job_id>.
    """
    data = request.get_json()
    if not data:
        return jsonify({'error': 'JSON body required'}), 400

    files   = data.get('files') or []
    out_fmt = (data.get('format') or '').lower().lstrip('.')
    out_dir = (data.get('output_dir') or '').rstrip('/')

    if not files:
        return jsonify({'error': 'No files selected'}), 400
    if not out_dir or not os.path.isdir(out_dir):
        return jsonify({'error': 'Output folder is not a valid directory'}), 400
    if out_fmt not in _FFMPEG_ARGS:
        return jsonify({'error': f'Unsupported output format: {out_fmt}'}), 400

    exts = set()
    for f in files:
        if not os.path.isfile(f):
            return jsonify({'error': f'File not found: {f}'}), 400
        exts.add(os.path.splitext(f)[1].lower().lstrip('.'))
    if len(exts) != 1:
        return jsonify({'error': 'All selected files must be the same filetype'}), 400

    src_ext = next(iter(exts))
    if out_fmt not in _convert_targets(src_ext):
        return jsonify({'error': f'.{src_ext} cannot be converted to .{out_fmt}'}), 400

    job_id = uuid.uuid4().hex[:12]
    job = {
        'id':         job_id,
        'format':     out_fmt,
        'output_dir': out_dir,
        'status':     'running',
        'current':    None,
        'files': [{'src': f, 'name': os.path.basename(f),
                   'status': 'queued', 'error': None, 'output': None} for f in files],
    }
    with _convert_lock:
        _convert_jobs[job_id] = job
    threading.Thread(target=_run_convert_job, args=(job_id,), daemon=True,
                     name=f'convert-{job_id}').start()
    logger.info(f"convert {job_id}: {len(files)} x .{src_ext} -> .{out_fmt} into {out_dir}")
    return jsonify({'job_id': job_id, 'count': len(files)})


@app.route('/api/convert/status')
def convert_status():
    """Return a snapshot of a conversion job's progress."""
    job_id = request.args.get('id', '')
    with _convert_lock:
        job = _convert_jobs.get(job_id)
        if not job:
            return jsonify({'error': 'Unknown job'}), 404
        return jsonify(json.loads(json.dumps(job)))


@app.route('/api/share/start', methods=['POST'])
def share_start():
    """Start a Quick Tunnel fileshare for one or more paths."""
    data = request.get_json() or {}
    paths = data.get('paths') or ([data['path']] if data.get('path') else [])
    paths = [p.strip() for p in paths if p.strip()]
    title = (data.get('title') or 'Quick Share').strip()

    if not paths:
        return jsonify({'error': 'No paths provided'}), 400
    for p in paths:
        if not os.path.exists(p):
            return jsonify({'error': f'Path not found: {p}'}), 400

    try:
        _stop_fileshare()

        subprocess.run(
            ['docker', 'network', 'create', '--driver', 'bridge', FILESHARE_NET],
            capture_output=True, timeout=10
        )

        cmd = ['docker', 'run', '-d', '--name', 'fileshare-miniserve', '--network', FILESHARE_NET]
        for p in paths:
            name = os.path.basename(p.rstrip('/'))
            cmd += ['-v', f'{p}:/share/{name}:ro']
        cmd += ['svenstaro/miniserve:latest', '--interfaces', '0.0.0.0', '--port', '8080',
                '--title', title, '/share']
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            logger.error(f'Fileshare miniserve start failed: {r.stderr}')
            return jsonify({'error': r.stderr}), 500

        cf_cmd = ['docker', 'run', '-d', '--name', 'fileshare-cloudflared', '--network', FILESHARE_NET,
                  'cloudflare/cloudflared:latest', 'tunnel', '--no-autoupdate']
        if CF_TUNNEL_TOKEN:
            cf_cmd += ['run', '--token', CF_TUNNEL_TOKEN]
        else:
            cf_cmd += ['--url', 'http://fileshare-miniserve:8080']
        r = subprocess.run(cf_cmd, capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            logger.error(f'Fileshare cloudflared start failed: {r.stderr}')
            return jsonify({'error': r.stderr}), 500

        # Named tunnel URL is known immediately; Quick Tunnel needs log polling
        if CF_TUNNEL_TOKEN and CF_TUNNEL_HOSTNAME:
            url = f'https://{CF_TUNNEL_HOSTNAME}'
            # Brief wait for tunnel to come up before returning
            time.sleep(3)
        else:
            url = None
            for _ in range(20):
                time.sleep(1)
                url = _get_tunnel_url()
                if url:
                    break

        logger.info(f'Fileshare started: paths={paths} url={url}')
        return jsonify({'success': True, 'url': url, 'paths': paths})

    except subprocess.TimeoutExpired:
        return jsonify({'error': 'Timed out starting fileshare'}), 500
    except Exception as e:
        logger.error(f'Fileshare start error: {e}')
        return jsonify({'error': str(e)}), 500


@app.route('/api/share/stop', methods=['POST'])
def share_stop():
    """Stop and remove fileshare containers."""
    try:
        _stop_fileshare()
        logger.info('Fileshare stopped')
        return jsonify({'success': True})
    except Exception as e:
        logger.error(f'Fileshare stop error: {e}')
        return jsonify({'error': str(e)}), 500


@app.route('/api/share/status', methods=['GET'])
def share_status():
    """Return current fileshare state: running, URL, and paths being shared."""
    try:
        inspect = subprocess.run(
            ['docker', 'inspect', '--format', '{{.State.Running}}', 'fileshare-cloudflared'],
            capture_output=True, text=True, timeout=5
        )
        running = inspect.stdout.strip() == 'true'
        url = _get_tunnel_url() if running else None

        paths = []
        if running:
            mounts = subprocess.run(
                ['docker', 'inspect', '--format',
                 '{{range .Mounts}}{{.Source}}|{{.Destination}}\n{{end}}',
                 'fileshare-miniserve'],
                capture_output=True, text=True, timeout=5
            )
            for line in mounts.stdout.strip().splitlines():
                if '|' in line:
                    src, dst = line.split('|', 1)
                    if dst.strip().startswith('/share/'):
                        paths.append(src.strip())

        return jsonify({'running': running, 'url': url, 'paths': paths})
    except Exception as e:
        return jsonify({'running': False, 'url': None, 'paths': [], 'error': str(e)})



# ── Jellyfin media file watcher ───────────────────────────────────────────────

JELLYFIN_WATCH_PATHS = [
    '/mnt/boston/media/videos',
    '/mnt/boston/media/music',
]
# Seconds to wait after the last file event before firing the scan (debounce)
JELLYFIN_SCAN_DEBOUNCE = 30

def _start_jellyfin_watcher():
    """Watch Jellyfin media directories and trigger a library rescan on new files."""
    try:
        from watchdog.observers import Observer
        from watchdog.events import FileSystemEventHandler
    except ImportError:
        logger.warning("watchdog not installed — Jellyfin file watcher disabled")
        return

    watch_paths = [p for p in JELLYFIN_WATCH_PATHS if os.path.isdir(p)]
    if not watch_paths:
        logger.info("No Jellyfin watch paths found on disk — file watcher skipped")
        return

    debounce_timer = [None]
    lock = threading.Lock()

    def _schedule_scan():
        with lock:
            if debounce_timer[0]:
                debounce_timer[0].cancel()
            t = threading.Timer(JELLYFIN_SCAN_DEBOUNCE, _trigger_jellyfin_scan)
            t.daemon = True
            debounce_timer[0] = t
            t.start()

    class _Handler(FileSystemEventHandler):
        def on_created(self, event):
            if not event.is_directory:
                logger.info(f"Jellyfin watcher: new file detected — {event.src_path}")
                _schedule_scan()

    observer = Observer()
    for path in watch_paths:
        observer.schedule(_Handler(), path, recursive=True)
        logger.info(f"Jellyfin file watcher armed on {path}")

    observer.daemon = True
    observer.start()


_start_jellyfin_watcher()


# =============================================================================
# PR preview containers (#6). Convention: agent-bus README § "Preview containers".
# Discovered by label only; never monitored, never controlled from here.
# =============================================================================

PREVIEW_HOST = os.environ.get('PREVIEW_HOST', '100.69.184.113')
PREVIEW_LABEL = 'dashboard.preview'


def _parse_preview(labels: dict, name: str, status: str, created: str) -> dict | None:
    """One preview entry from a container's labels, or None if the labels are unusable."""
    project = (labels.get(f'{PREVIEW_LABEL}.project') or '').strip().lower()
    port = (labels.get(f'{PREVIEW_LABEL}.port') or '').strip()
    if not project or not port.isdigit():
        return None
    pr = (labels.get(f'{PREVIEW_LABEL}.pr') or '').strip()
    path = (labels.get(f'{PREVIEW_LABEL}.path') or '/').strip() or '/'
    if not path.startswith('/'):
        path = '/' + path
    return {
        'project': project,
        'pr': int(pr) if pr.isdigit() else None,
        'port': int(port),
        'url': f'http://{PREVIEW_HOST}:{port}{path}',
        'container': name,
        'status': status,
        'created': created,
    }


def _collect_previews() -> list[dict]:
    """Every running container carrying dashboard.preview.* labels."""
    code, out, err = _run_cmd(['docker', 'ps', '-q', '--filter', f'label={PREVIEW_LABEL}.project'], timeout=10)
    if code != 0:
        raise RuntimeError(err or 'docker ps failed')
    ids = out.split()
    if not ids:
        return []
    code, out, err = _run_cmd(['docker', 'inspect', '--format',
                               '{{json .Config.Labels}}\t{{.Name}}\t{{.State.Status}}\t{{.Created}}', *ids],
                              timeout=10)
    if code != 0:
        raise RuntimeError(err or 'docker inspect failed')
    entries = []
    for line in out.splitlines():
        try:
            labels_json, name, status, created = line.split('\t')
            entry = _parse_preview(json.loads(labels_json) or {}, name.lstrip('/'), status, created)
        except ValueError:
            continue
        if entry:
            entries.append(entry)
    entries.sort(key=lambda e: (e['pr'] is None, e['pr'] or 0))
    return entries


def _preview_owner_key(services: list[dict]) -> dict[str, str]:
    """Label value -> service key: the key itself, the service name, and any preview_names."""
    owner = {}
    for svc in services:
        for n in [svc['key'], svc['name'].lower(), *svc.get('preview_names', [])]:
            owner.setdefault(n.lower(), svc['key'])
    return owner


@app.route('/api/previews')
def list_previews():
    """Running preview containers, grouped by service key: {"previews": {"funforge": [...]}}."""
    try:
        entries = _collect_previews()
    except RuntimeError as ex:
        return jsonify({'error': str(ex)}), 500
    owner = _preview_owner_key(_load_services()['services'])
    grouped: dict[str, list] = {}
    for e in entries:
        grouped.setdefault(owner.get(e['project'], e['project']), []).append(e)
    return jsonify({'previews': grouped})


@app.route('/api/services')
def list_services():
    """The registry merged with live state: container status, page check, running previews."""
    reg = _load_services()
    services = reg['services']
    code, out, _ = _run_cmd(['docker', 'ps', '-a', '--format', '{{.Names}}|{{.Status}}'], timeout=10)
    live = dict(line.split('|', 1) for line in out.splitlines() if '|' in line) if code == 0 else {}
    with _card_health_lock:
        pages = dict(_card_health)
    try:
        previews, preview_error = _collect_previews(), None
    except RuntimeError as ex:
        previews, preview_error = [], str(ex)
    owner = _preview_owner_key(services)
    by_key: dict[str, list] = {}
    unmatched = []
    for p in previews:
        key = owner.get(p['project'])
        (by_key.setdefault(key, []) if key else unmatched).append(p)

    out_services = []
    for svc in services:
        item = dict(svc)
        ctr = CONTAINERS.get(svc['key'], {}).get('name') if svc.get('controls') == 'container' else None
        if svc.get('controls') == 'self':
            ctr = 'dashboard'
        raw = live.get(ctr, '') if ctr else ''
        item['container'] = {
            'name': ctr,
            'state': ('running' if raw.lower().startswith('up') else 'stopped' if raw else 'missing') if ctr else None,
            'health': ('unhealthy' if '(unhealthy)' in raw else 'healthy' if '(healthy)' in raw
                       else 'starting' if '(starting)' in raw else None),
            'status': raw or None,
        }
        item['page'] = pages.get(svc.get('url'))
        item['previews'] = by_key.get(svc['key'], [])
        out_services.append(item)
    return jsonify({'categories': reg.get('categories', []), 'services': out_services,
                    'unmatched_previews': unmatched, 'preview_error': preview_error,
                    'open_prs': _read_open_prs(out_services), 'chat': _chat_info()})


# Message an agent from the Dashboard (#46): posts to Brandon's DM with her, as Brandon,
# so the agent-bus router wakes her exactly as if he had typed it. Needs his Mattermost
# personal access token in .env (MM_TOKEN); without it the page opens the DM instead.
ROSTER_FILE = os.environ.get('ROSTER_FILE', '/home/brandon/projects/agent-bus/roster.yaml')
MM_URL = os.environ.get('MM_URL', 'http://localhost:8015').rstrip('/')
MM_TOKEN = os.environ.get('MM_TOKEN', '')
MESSAGE_MAX = 4000


def _roster() -> dict:
    import yaml
    try:
        with open(ROSTER_FILE) as f:
            doc = yaml.safe_load(f) or {}
    except Exception:
        return {'agents': [], 'site_url': None, 'team': None}
    chat = doc.get('chat') or {}
    return {'agents': sorted(a['username'] for a in doc.get('agents') or [] if a.get('username')),
            'site_url': chat.get('site_url'), 'team': chat.get('team')}


def _chat_info() -> dict:
    r = _roster()
    return {**r, 'can_send': bool(MM_TOKEN) and not PREVIEW_MODE, 'preview': PREVIEW_MODE}


@app.route('/api/message', methods=['POST'])
def api_message():
    body = request.get_json(silent=True) or {}
    agent, text = (body.get('agent') or '').strip().lower(), (body.get('text') or '').strip()
    if agent not in _roster()['agents']:
        return jsonify({'error': f'"{agent}" is not an agent on the roster'}), 400
    if not text or len(text) > MESSAGE_MAX:
        return jsonify({'error': f'message must be 1-{MESSAGE_MAX} characters'}), 400
    if not MM_TOKEN:
        return jsonify({'error': 'MM_TOKEN is not set in the Dashboard .env'}), 501
    h = {'Authorization': f'Bearer {MM_TOKEN}'}
    try:
        me = requests.get(f'{MM_URL}/api/v4/users/me', headers=h, timeout=10)
        me.raise_for_status()
        her = requests.get(f'{MM_URL}/api/v4/users/username/{agent}', headers=h, timeout=10)
        her.raise_for_status()
        dm = requests.post(f'{MM_URL}/api/v4/channels/direct', headers=h, timeout=10,
                           json=[me.json()['id'], her.json()['id']])
        dm.raise_for_status()
        post = requests.post(f'{MM_URL}/api/v4/posts', headers=h, timeout=10,
                             json={'channel_id': dm.json()['id'], 'message': text})
        post.raise_for_status()
    except requests.RequestException as ex:
        code = getattr(getattr(ex, 'response', None), 'status_code', None)
        return jsonify({'error': f'Mattermost refused or unreachable ({code or ex.__class__.__name__})'}), 502
    return jsonify({'ok': True, 'agent': agent, 'post_id': post.json().get('id')})


OPEN_PRS_FILE = os.environ.get('OPEN_PRS_FILE', '/home/brandon/projects/docker/logs/deploy/open_prs.json')
OPEN_PRS_STALE_S = 15 * 60  # written every ~2 min by the reconciler (docker#80)


def _read_open_prs(services: list[dict]) -> dict:
    """Every open PR across bmbell23 repos (docker#80), each linked to its running review copy if any."""
    try:
        with open(OPEN_PRS_FILE) as f:
            doc = json.load(f)
    except FileNotFoundError:
        return {'prs': [], 'missing': True}
    except Exception as ex:
        return {'prs': [], 'error': f'open_prs.json unreadable: {ex}'}
    stale = None
    try:
        age = time.time() - datetime.fromisoformat(doc['updated'].replace('Z', '+00:00')).timestamp()
        if age > OPEN_PRS_STALE_S:
            stale = f'PR list last updated {int(age // 60)} min ago'
    except Exception:
        stale = 'PR list has no valid "updated" time'
    previews = {}
    for svc in services:
        repo = (svc.get('repo') or '').split('/')[-1].lower()
        for p in svc.get('previews', []):
            if repo and p.get('pr') is not None:
                previews[(repo, p['pr'])] = p['url']
    prs = []
    for pr in doc.get('prs') or []:
        branch = pr.get('branch') or ''
        prs.append({**pr, 'agent': branch.split('/', 1)[0] if '/' in branch else None,
                    'preview_url': previews.get(((pr.get('repo') or '').lower(), pr.get('number')))})
    return {'prs': prs, 'updated': doc.get('updated'), 'stale': stale}

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.environ.get('PORT', '8001')), debug=False)

