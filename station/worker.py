"""Only this process owns /dev/meshcore. Web requests arrive through a DB queue."""
import asyncio
import json
import logging
import os
import smtplib
from email.message import EmailMessage
from datetime import timedelta
from sqlalchemy import select
from station.config import RADIO_DEVICE, RADIO_POWER_SOURCE
from station.routing import normalize_scope
from station.tx_tracking import expected_ack, received_ack, match_channel_echo
from station.geo import contact_role
from station.node_adverts import advertise_wait, coords_ok
from station.secure import unseal_key
from station.channel_keys import select_channel_key, explicit_channel_key, channel_key_kind
from station.db import (initialize, Session, Contact, Message, Sample, Alert, Command, AddressEntry, RxActivity,
                        RadioEvent, TxEvidence, StationStatus, status_set, record_event, utcnow)

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('station.worker')

def jsonsafe(value):
    if isinstance(value, bytes): return value.hex()
    if isinstance(value, dict): return {str(jsonsafe(k)): jsonsafe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)): return [jsonsafe(v) for v in value]
    if isinstance(value, (int, float, str, type(None), bool)): return value
    return str(value)

def record_contact(key, contact, observed=False):
    obj = jsonsafe(contact) if isinstance(contact, dict) else {}
    pk = str(jsonsafe(obj.get('public_key') or key)).lower()
    if not pk or pk == 'none': return
    with Session.begin() as db:
        row = db.get(Contact, pk)
        if row is None:
            row = Contact(public_key=pk, first_seen=utcnow())
            db.add(row)
        row.name = str(obj.get('adv_name') or obj.get('name') or pk[:12])[:200]
        row.role = contact_role(obj)[:80]
        if observed:
            row.last_seen = utcnow()
        row.detail = obj

def radio_rx_event(kind, data):
    """Persist only well-defined RX metadata; never store raw payloads or private keys."""
    info = data if isinstance(data, dict) else {}
    def numeric(*keys):
        for key in keys:
            x = info.get(key)
            if isinstance(x, (int, float)) and not isinstance(x, bool): return float(x)
        return None
    def channel_idx():
        c = info.get('channel_idx', info.get('channel'))
        try: return int(c) if c is not None and 0 <= int(c) <= 7 else None
        except (ValueError, TypeError): return None
    summaries = {
        'channel':'Channel message decoded', 'direct':'Direct message decoded',
        'advert':'Node advertisement', 'new_contact':'New contact detected',
        'rx_log':'RF receive log event',
    }
    with Session.begin() as db:
        db.add(RxActivity(kind=kind, summary=summaries.get(kind, kind),
                          source=str(info.get('pubkey_prefix') or info.get('source') or '')[:130],
                          channel=channel_idx(), rssi=numeric('rssi','last_rssi'),
                          snr=numeric('snr','last_snr'),
                          detail={key: info[key] for key in ('path_len', 'txt_type', 'direction')
                                  if key in info and isinstance(info[key], (int, float, str, bool))}))

class Collector:
    def __init__(self):
        self.mesh = None
        self.mode = 'serial'
        self.last_alert = None
        self.local_name = 'Local node'
        self.previous_packet_stats = None
        self.rx_log_last_cleanup = None
        self.active_scope = None  # None means unknown until explicitly applied

    async def handle(self, kind, event):
        data = jsonsafe(getattr(event, 'payload', {}))
        # Raw radio payloads are deliberately excluded from storage.
        if kind in ('channel', 'direct', 'advert', 'new_contact', 'rx_log'):
            radio_rx_event(kind, data)
        if kind in ('rx_log',):
            return
        # Intentionally do not dump private key material or device secrets into the DB.
        if kind == 'direct':
            with Session.begin() as db:
                db.add(Message(direction='in', kind='direct', target='',
                               sender=str(data.get('pubkey_prefix', 'unknown')),
                               body=str(data.get('text', '')), meta=data))
        elif kind == 'channel':
            with Session.begin() as db:
                db.add(Message(direction='in', kind='channel',
                               target=str(data.get('channel_idx', '0')),
                               sender=str(data.get('pubkey_prefix', 'channel')),
                               body=str(data.get('text', '')), meta=data))
            # A channel echo can be recognized only if the incoming packet
            # includes original sender timestamp, channel, exact text, and a hop.
            # Missing evidence leaves the outbound message unconfirmed.
            with Session.begin() as db:
                recent = db.scalars(select(Message).where(
                    Message.direction == 'out', Message.kind == 'channel',
                    Message.ts >= utcnow() - timedelta(minutes=10)
                ).order_by(Message.id.desc()).limit(100)).all()
                matches = [row for row in recent if match_channel_echo(
                    data, channel=row.target, body=row.body, send_ts=row.ts)]
                if len(matches) == 1:
                    row = matches[0]
                    prior = db.scalars(select(TxEvidence).where(
                        TxEvidence.message_id == row.id,
                        TxEvidence.kind == 'channel_echo').limit(1)).first()
                    if prior is None:
                        db.add(TxEvidence(message_id=row.id, kind='channel_echo',
                                          detail={'path_len': int(data['path_len']),
                                                  'source': 'matching_decoded_channel_event'}))
                elif len(matches) > 1:
                    log.info('Ambiguous channel echo; no TX evidence recorded')
        elif kind == 'ack':
            code = received_ack(data)
            if code:
                # Correlate only a direct-message expected ACK checksum and only
                # within a bounded time window. Never interpret channel ACKs as delivery.
                with Session.begin() as db:
                    recent = db.scalars(select(Message).where(
                        Message.direction == 'out', Message.kind == 'direct',
                        Message.status == 'sent_unconfirmed',
                        Message.ts >= utcnow() - timedelta(minutes=30)
                    ).order_by(Message.id.desc()).limit(100)).all()
                    matches = [row for row in recent
                               if expected_ack(row.meta or {}) == code]
                    if len(matches) == 1:
                        row = matches[0]
                        row.status = 'acknowledged'
                        db.add(TxEvidence(message_id=row.id, kind='direct_ack',
                                          detail={'ack_match': True}))
                    elif len(matches) > 1:
                        log.warning('Ambiguous direct ACK; no message status changed')
        elif kind in ('advert', 'new_contact'):
            safe = {k: v for k, v in data.items() if not any(t in k.lower() for t in ('secret', 'private_key', 'password'))} if isinstance(data, dict) else {}
            record_event(kind, safe)
            if kind == 'advert' and isinstance(data, dict) and isinstance(data.get('public_key'), (str, bytes)):
                record_contact(data['public_key'], data, observed=True)
            if kind == 'new_contact':
                try: await self.refresh_contacts()
                except Exception as exc: log.warning('Contact refresh: %s', exc)
        else:
            record_event(kind, data)

    async def connect(self):
        from meshcore import MeshCore, EventType
        self.previous_packet_stats = None  # radio may have restarted
        self.mesh = await MeshCore.create_serial(RADIO_DEVICE, 115200)
        if self.mesh is None or not getattr(self.mesh, 'is_connected', True):
            raise RuntimeError('Serial MeshCore connection not established')
        for etype, kind in [('CONTACT_MSG_RECV', 'direct'), ('CHANNEL_MSG_RECV', 'channel'),
                            ('ACK', 'ack'), ('ADVERTISEMENT', 'advert'),
                            ('NEW_CONTACT', 'new_contact'), ('PATH_UPDATE', 'path'),
                            ('RX_LOG_DATA', 'rx_log')]:
            if hasattr(EventType, etype):
                async def callback(event, capture=kind):
                    try: await self.handle(capture, event)
                    except Exception: log.exception('Failed processing radio event %s', capture)
                self.mesh.subscribe(getattr(EventType, etype), callback)
        # Cache the radio's own configured name so sent records identify the sender.
        from meshcore import EventType
        try:
            self_info = await asyncio.wait_for(self.mesh.commands.send_appstart(), timeout=12)
            if self_info.type != EventType.ERROR and isinstance(self_info.payload, dict):
                own = jsonsafe(self_info.payload)
                self.local_name = str(own.get('name') or own.get('adv_name') or 'Local node')[:100]
                status_set('radio_config', {k: own[k] for k in
                    ('name', 'radio_freq', 'radio_bw', 'radio_sf', 'radio_cr', 'tx_power', 'adv_lat', 'adv_lon', 'adv_loc_policy')
                    if k in own} | {'name': self.local_name})
        except Exception as exc:
            log.warning('Unable to read local radio name: %s', exc)
        # Report only radio fields actually supplied by firmware; unknown policy is NOT 'off'.
        try:
            observed = jsonsafe(self_info.payload) if isinstance(self_info.payload, dict) else {}
            fields = {k: observed[k] for k in ('adv_lat', 'adv_lon', 'adv_loc_policy', 'advert_loc_policy') if k in observed}
            status_set('radio_location_observed', {'readback': fields, 'policy_verified': bool('adv_loc_policy' in fields or 'advert_loc_policy' in fields),
                                                    'source': 'send_appstart'})
        except Exception as exc:
            log.warning('Radio location readback unavailable: %s', exc)
        # Observe the actual path-hash mode, if this SDK/firmware supports it.
        try:
            await self.read_hash_mode()
        except Exception as exc:
            log.warning('Path-hash read unavailable: %s', exc)
        # Reapply ONLY an explicitly saved Station scope after reconnect.
        with Session() as db:
            cfg = db.get(StationStatus, 'routing_policy')
            policy = dict(cfg.value or {}) if cfg else {}
        if policy.get('scope_configured'):
            try:
                await self.apply_scope(policy['default_scope'])
            except Exception as exc:
                log.warning('Saved flood scope could not be restored: %s', exc)
                record_event('routing_scope_restore_failed', {'error': str(exc)[:160]})
        else:
            self.active_scope = None
        await self.apply_contact_policy(own if 'own' in locals() else None)
        await self.mesh.start_auto_message_fetching()
        status_set('radio', {'connected': True, 'mode': 'serial', 'device': RADIO_DEVICE})
        with Session.begin() as db:
            for alert in db.scalars(select(Alert).where(Alert.resolved == False, Alert.message.like('Collector offline:%'))).all():
                alert.resolved = True
        record_event('connected', {'mode': 'serial', 'device': RADIO_DEVICE})
        await self.refresh_contacts()
        await self.refresh_channels()
        await self.poll_radio()

    async def close(self):
        if self.mesh:
            try: await self.mesh.stop_auto_message_fetching()
            except Exception: pass
            try: await self.mesh.disconnect()
            except Exception: pass
            self.mesh = None
        status_set('radio', {'connected': False, 'mode': self.mode, 'device': RADIO_DEVICE})

    async def apply_contact_policy(self, self_info=None):
        """Configure firmware auto-add, not host-side contact deletion.

        Exclude repeaters, include chat/companions, and overwrite the oldest
        non-favourite contact at radio capacity. Preserve room/sensor choices,
        hop limit, and any other existing auto-add flag bits.
        """
        from meshcore import EventType

        commands = self.mesh.commands
        if not all(hasattr(commands, name) for name in
                   ('get_autoadd_config', 'set_autoadd_config', 'set_manual_add_contacts')):
            status_set('contact_policy', {'verified': False, 'error': 'SDK lacks contact-policy commands'})
            return

        try:
            current = await asyncio.wait_for(commands.get_autoadd_config(), timeout=12)
            if current is None or current.type == EventType.ERROR or not isinstance(current.payload, dict):
                raise RuntimeError('Radio did not return auto-add configuration')
            value = current.payload.get('config')
            if not isinstance(value, int) or not 0 <= value <= 255:
                raise RuntimeError('Invalid auto-add configuration from radio')

            # 0x01 overwrite oldest non-favorite; 0x02 chat; 0x04 repeater.
            desired = (value | 0x01 | 0x02) & ~0x04
            if desired != value:
                result = await asyncio.wait_for(commands.set_autoadd_config(desired), timeout=12)
                if result is None or result.type == EventType.ERROR:
                    raise RuntimeError('Radio rejected auto-add configuration')

            # The firmware applies the type-selection mask only when manual
            # contact selection mode is enabled. Preserve unrelated radio
            # preferences through the SDK's single-setting updater.
            existing_mode = (self_info or {}).get('manual_add_contacts')
            if existing_mode is not True and existing_mode != 1:
                result = await asyncio.wait_for(commands.set_manual_add_contacts(True), timeout=12)
                if result is None or result.type == EventType.ERROR:
                    raise RuntimeError('Radio rejected contact type filtering')

            check = await asyncio.wait_for(commands.get_autoadd_config(), timeout=12)
            if check is None or check.type == EventType.ERROR or not isinstance(check.payload, dict):
                raise RuntimeError('Contact policy readback failed')
            confirmed = check.payload.get('config')
            if confirmed != desired:
                raise RuntimeError('Contact policy readback differs from requested settings')
            mode_check = await asyncio.wait_for(commands.send_appstart(), timeout=12)
            if (mode_check is None or mode_check.type == EventType.ERROR
                    or not isinstance(mode_check.payload, dict)
                    or not (int(mode_check.payload.get('manual_add_contacts', 0)) & 1)):
                raise RuntimeError('Contact type filtering mode could not be verified')

            status_set('contact_policy', {
                'verified': True, 'config': confirmed, 'chat_auto_add': True,
                'repeater_auto_add': False, 'overwrite_oldest_non_favorite': True,
                'other_types_preserved': True, 'max_hops': check.payload.get('max_hops'),
                'applied_at': utcnow().isoformat(),
                'note': 'Firmware evicts oldest non-favorite, not least recently active; existing repeaters are not removed.'
            })
        except Exception as exc:
            log.warning('Could not apply companion contact policy: %s', exc)
            status_set('contact_policy', {'verified': False, 'error': str(exc)[:180]})

    async def refresh_contacts(self):
        from meshcore import EventType
        result = await self.mesh.commands.get_contacts()
        if result.type == EventType.ERROR: raise RuntimeError(str(result.payload))
        payload = result.payload or {}
        if isinstance(payload, dict) and isinstance(payload.get('contacts'), (dict, list)):
            payload = payload['contacts']
        if isinstance(payload, dict):
            entries = list(payload.items())
        elif isinstance(payload, list):
            entries = [(item.get('public_key') or item.get('pubkey') or '', item)
                       for item in payload if isinstance(item, dict)]
        else:
            raise RuntimeError('Unknown contact-list response')
        with Session() as db:
            before = set(db.scalars(select(Contact.public_key)).all())
        discovered = 0
        for key, item in entries:
            if isinstance(item, dict):
                pk = str(jsonsafe(item.get('public_key') or key)).lower()
                if pk and pk not in before:
                    discovered += 1
                    before.add(pk)
                record_contact(key, item)
        info = {'radio_contacts': len(entries), 'new_in_sync': discovered,
                'sync_at': utcnow().isoformat()}
        status_set('contact_sync', info)
        record_event('contacts_refreshed', info)
        return info

    async def refresh_channels(self):
        from meshcore import EventType
        channels = []
        for index in range(8):
            entry = {'index': index, 'name': '', 'configured': False}
            try:
                result = await asyncio.wait_for(self.mesh.commands.get_channel(index), timeout=5)
                if result.type != EventType.ERROR and isinstance(result.payload, dict):
                    name = str(result.payload.get('channel_name') or result.payload.get('name') or '')[:50]
                    entry.update(name=name, configured=bool(name), key_kind=channel_key_kind(name, result.payload))
            except Exception as exc:
                log.debug('Channel %d unavailable: %s', index, exc)
            channels.append(entry)
        status_set('channels', channels)

    async def poll_radio(self):
        from meshcore import EventType
        captured = {}
        for name, method in ([('battery', 'get_bat')] if RADIO_POWER_SOURCE != 'usb' else []) + [('core', 'get_stats_core'),
                             ('radio', 'get_stats_radio'), ('packets', 'get_stats_packets')]:
            try:
                result = await asyncio.wait_for(getattr(self.mesh.commands, method)(), timeout=12)
                if result.type != EventType.ERROR: captured[name] = jsonsafe(result.payload)
            except Exception as exc: log.warning('%s sample failed: %s', name, exc)
        def number(data, *names):
            if not isinstance(data, dict): return None
            for key in names:
                if key in data and isinstance(data[key], (int, float)):
                    return float(data[key])
            return None
        with Session.begin() as db:
            db.add(Sample(battery_pct=None if RADIO_POWER_SOURCE == 'usb' else number(captured.get('battery'), 'battery_pct'),
                          noise_floor=number(captured.get('radio'), 'noise_floor', 'noise_floor_dbm'),
                          uptime=number(captured.get('core'), 'uptime', 'uptime_seconds'),
                          rssi=number(captured.get('radio'), 'last_rssi', 'rssi', 'last_rssi_dbm'),
                          snr=number(captured.get('radio'), 'last_snr', 'snr', 'last_snr_db'),
                          packets_rx=number(captured.get('packets'), 'recv', 'rx', 'rx_count', 'num_recv'),
                          packets_tx=number(captured.get('packets'), 'sent', 'tx', 'tx_count', 'num_sent'),
                          stats=captured))
        status_set('last_stats', captured)
        # Counter samples are aggregate statistics, NOT identifiable packet events.
        packet = captured.get('packets') if isinstance(captured.get('packets'), dict) else None
        if packet is not None:
            previous = self.previous_packet_stats
            if previous is not None:
                rx = packet.get('recv')
                older = previous.get('recv')
                errors = packet.get('recv_errors')
                old_errors = previous.get('recv_errors')
                if all(isinstance(x, (int, float)) and not isinstance(x, bool)
                       for x in (rx, older, errors, old_errors)):
                    if rx >= older and errors >= old_errors:
                        increment, error_increment = int(rx - older), int(errors - old_errors)
                        if increment or error_increment:
                            with Session.begin() as db:
                                db.add(RxActivity(kind='counter_delta', summary='RF counter change (sample interval)',
                                                  count=increment, errors=error_increment,
                                                  detail={'interval': 'since preceding radio sample; not individual timestamps'}))
                    else:
                        with Session.begin() as db:
                            db.add(RxActivity(kind='counter_reset', summary='Radio packet counters reset', count=0))
            self.previous_packet_stats = packet
        # Keep this operational log bounded; retaining 7 days limits database growth.
        if self.rx_log_last_cleanup is None or (utcnow() - self.rx_log_last_cleanup) > timedelta(hours=1):
            from sqlalchemy import delete
            with Session.begin() as db:
                db.execute(delete(RxActivity).where(RxActivity.ts < utcnow() - timedelta(days=7)))
                # Cap at 50,000 recent entries even on a busy public mesh.
                cutoff = db.scalar(select(RxActivity.id).order_by(RxActivity.id.desc()).offset(49999).limit(1))
                if cutoff is not None:
                    db.execute(delete(RxActivity).where(RxActivity.id < cutoff))
            self.rx_log_last_cleanup = utcnow()

    async def read_hash_mode(self):
        from meshcore import EventType
        if not hasattr(self.mesh.commands, 'get_path_hash_mode'):
            raise RuntimeError('Installed MeshCore SDK lacks get_path_hash_mode')
        response = await asyncio.wait_for(self.mesh.commands.get_path_hash_mode(), timeout=12)
        if hasattr(response, 'type'):
            if response.type == EventType.ERROR:
                raise RuntimeError('Firmware rejected path-hash query')
            data = response.payload
        else:
            data = response
        if isinstance(data, dict):
            data = next((data[k] for k in ('mode', 'path_hash_mode', 'value') if k in data), None)
        mode = int(data)
        if mode not in (0, 1, 2):
            raise RuntimeError('Unexpected path-hash mode from radio')
        status_set('routing_observed', {'path_hash_bytes': mode + 1})
        return mode + 1

    async def apply_scope(self, scope):
        from meshcore import EventType
        if not hasattr(self.mesh.commands, 'set_flood_scope'):
            raise RuntimeError('Installed MeshCore SDK lacks set_flood_scope')
        clean = normalize_scope(scope)
        result = await asyncio.wait_for(self.mesh.commands.set_flood_scope(clean), timeout=12)
        if result is None or getattr(result, 'type', None) == EventType.ERROR:
            raise RuntimeError('Radio did not accept flood scope')
        self.active_scope = clean
        return clean

    async def execute(self, cmd):
        args = cmd.args or {}
        if cmd.kind == 'contacts': return await self.refresh_contacts()
        if cmd.kind == 'advert':
            from meshcore import EventType
            flood = bool(args.get('flood', False))
            with Session() as db:
                last = db.get(StationStatus, 'advert_last_sent')
                stored = dict(last.value or {}) if last else {}
            wait = advertise_wait(stored, flood, utcnow())
            if wait: raise RuntimeError(f'Advertisement cooldown: {wait} seconds remaining')
            result = await asyncio.wait_for(self.mesh.commands.send_advert(flood=flood), timeout=15)
            if result is None or result.type == EventType.ERROR: raise RuntimeError('Radio rejected advertisement')
            mode = 'flood' if flood else 'local'
            stored[mode] = utcnow().isoformat()
            status_set('advert_last_sent', stored)
            record_event('outgoing_advert_accepted', {'mode': mode, 'command_accepted': True})
            return {'accepted': True, 'mode': mode, 'delivery_confirmed': False}
        if cmd.kind == 'node_location':
            from meshcore import EventType
            mode = args.get('mode')
            if mode not in ('share', 'private', 'hide'): raise ValueError('Invalid location mode')
            if mode == 'hide':
                r = await asyncio.wait_for(self.mesh.commands.set_advert_loc_policy(0), timeout=12)
                if r is None or r.type == EventType.ERROR: raise RuntimeError('Radio rejected location sharing disable')
            else:
                lat, lon = args.get('latitude'), args.get('longitude')
                if not coords_ok(lat, lon): raise ValueError('Invalid coordinates')
                # Privacy-first: disable sharing BEFORE writing coordinates for private mode.
                if mode == 'private':
                    r = await asyncio.wait_for(self.mesh.commands.set_advert_loc_policy(0), timeout=12)
                    if r is None or r.type == EventType.ERROR: raise RuntimeError('Radio rejected private location policy')
                r = await asyncio.wait_for(self.mesh.commands.set_coords(float(lat), float(lon)), timeout=12)
                if r is None or r.type == EventType.ERROR: raise RuntimeError('Radio rejected coordinates')
                if mode == 'share':
                    r = await asyncio.wait_for(self.mesh.commands.set_advert_loc_policy(1), timeout=12)
                    if r is None or r.type == EventType.ERROR: raise RuntimeError('Coordinates saved, but radio rejected location sharing')
            info = await asyncio.wait_for(self.mesh.commands.send_appstart(), timeout=12)
            payload = jsonsafe(info.payload) if info is not None and info.type != EventType.ERROR and isinstance(info.payload, dict) else {}
            fields = {k: payload[k] for k in ('adv_lat','adv_lon','adv_loc_policy','advert_loc_policy') if k in payload}
            verified = ('adv_loc_policy' in fields or 'advert_loc_policy' in fields)
            status_set('radio_location_observed', {'readback':fields, 'policy_verified':verified,
                'last_write_mode':mode, 'write_accepted_at':utcnow().isoformat(), 'source':'post-write appstart'})
            record_event('node_location_command_accepted', {'mode':mode, 'policy_readback_available':verified})
            return {'accepted': True, 'mode':mode, 'policy_readback_available':verified,
                    'note':'Readback is not available on all firmware. Saving radio coordinates does not send an advertisement.'}
        if cmd.kind == 'send':
            kind = args.get('kind')
            dest = str(args.get('destination', ''))
            body = str(args.get('text', ''))
            if len(body) > 180 or not body.strip(): raise ValueError('Message length must be 1-180 characters')
            if kind not in ('direct', 'channel'): raise ValueError('Invalid message kind')
            if kind == 'direct':
                with Session() as db:
                    contact = db.get(Contact, dest)
                    if contact is None: raise ValueError('Choose a known contact')
                result = await self.mesh.commands.send_msg(dest, body)
            else:
                if not dest.isdecimal() or not 0 <= int(dest) <= 7:
                    raise ValueError('Invalid channel index 0-7')
                with Session() as db:
                    row = db.get(StationStatus, 'routing_policy')
                    route = dict(row.value or {}) if row else {}
                overrides = route.get('channel_scopes') or {}
                override = overrides.get(dest)
                if override is not None:
                    if not route.get('scope_configured'):
                        raise RuntimeError('Channel scope override requires configured default scope')
                    if self.active_scope is None:
                        raise RuntimeError('Default flood scope has not been applied to the radio')
                    baseline = self.active_scope
                    try:
                        if override != baseline:
                            await self.apply_scope(override)
                        result = await self.mesh.commands.send_chan_msg(int(dest), body)
                    finally:
                        if self.active_scope != baseline:
                            try:
                                await self.apply_scope(baseline)
                            except Exception:
                                log.exception('CRITICAL: could not restore flood scope after channel TX')
                                record_event('routing_scope_restore_failed', {'channel': dest})
                                raise
                else:
                    result = await self.mesh.commands.send_chan_msg(int(dest), body)
            from meshcore import EventType
            if result.type == EventType.ERROR: raise RuntimeError(str(result.payload))
            data = jsonsafe(result.payload)
            response = data if isinstance(data, dict) else {'response': data}
            # Store only ACK checksum metadata required for exact correlation.
            # A radio-accepted channel message remains delivery-unconfirmed.
            safe_response = {k: v for k, v in response.items()
                             if k not in ('private_key', 'secret', 'password')}
            with Session.begin() as db:
                msg = Message(direction='out', kind=kind, target=dest, sender=self.local_name, body=body,
                              status='sent_unconfirmed', meta=safe_response)
                db.add(msg)
                db.flush()
                db.add(TxEvidence(message_id=msg.id, kind='radio_accepted',
                                  detail={'kind': kind, 'ack_expected': bool(expected_ack(response)) if kind == 'direct' else False}))
            record_event('outgoing_command_accepted', {'kind': kind, 'destination': dest})
            return {'accepted': True, 'radio_response': data}
        if cmd.kind == 'read_routing':
            return {'path_hash_bytes': await self.read_hash_mode(),
                    'scope': 'Not readable from SDK; use Station-managed policy'}
        if cmd.kind == 'configure_routing':
            from meshcore import EventType
            path_bytes = args.get('path_hash_bytes')
            if path_bytes is not None:
                response = await asyncio.wait_for(self.mesh.commands.set_path_hash_mode(int(path_bytes) - 1), timeout=12)
                if response is None or getattr(response, 'type', None) == EventType.ERROR:
                    raise RuntimeError('Radio rejected path hash setting')
                actual = await self.read_hash_mode()
                if actual != path_bytes:
                    raise RuntimeError(f'Path hash readback {actual} bytes differs from requested {path_bytes}')
            apply_default = bool(args.get('apply_scope'))
            with Session() as db:
                row = db.get(StationStatus, 'routing_policy')
                old = dict(row.value or {}) if row else {}
            if apply_default:
                await self.apply_scope(args['default_scope'])
            new_policy = {
                'catalog': args['catalog'],
                'channel_scopes': args['channel_scopes'],
                'default_scope': args['default_scope'] if apply_default else old.get('default_scope', ''),
                'scope_configured': apply_default or old.get('scope_configured', False),
            }
            status_set('routing_policy', new_policy)
            record_event('routing_configured', {
                'path_hash_bytes': path_bytes,
                'default_scope': new_policy['default_scope'] if apply_default else 'unchanged',
                'channel_override_count': len(new_policy['channel_scopes']),
            })
            return {'accepted': True, 'path_hash_bytes': path_bytes,
                    'scope_applied': apply_default, 'scope_verified': False,
                    'channel_override_count': len(new_policy['channel_scopes'])}
        if cmd.kind == 'read_radio':
            from meshcore import EventType
            info = await self.mesh.commands.send_appstart()
            if info.type == EventType.ERROR: raise RuntimeError(str(info.payload))
            safe = jsonsafe(info.payload or {})
            permitted = ('name','radio_freq','radio_bw','radio_sf','radio_cr','tx_power','adv_lat','adv_lon')
            result = {k: safe[k] for k in permitted if k in safe}
            status_set('radio_config', result)
            return result
        if cmd.kind == 'configure_radio':
            updates = args.get('updates') or {}
            from meshcore import EventType
            result_data = {}
            if 'name' in updates:
                response = await self.mesh.commands.set_name(updates['name'])
                if response.type == EventType.ERROR: raise RuntimeError('Unable to set node name')
                result_data['name'] = updates['name']
                self.local_name = updates['name']
                with Session() as db:
                    current = db.get(StationStatus, 'radio_config')
                    cached = dict(current.value or {}) if current else {}
                status_set('radio_config', {**cached, 'name': self.local_name})
            if 'tx_power' in updates:
                response = await self.mesh.commands.set_tx_power(updates['tx_power'])
                if response.type == EventType.ERROR: raise RuntimeError('Unable to set TX power')
                result_data['tx_power'] = updates['tx_power']
            if 'radio_freq' in updates:
                response = await self.mesh.commands.set_radio(updates['radio_freq'], updates['radio_bw'], updates['radio_sf'], updates['radio_cr'])
                if response.type == EventType.ERROR: raise RuntimeError('Unable to apply radio preset')
                result_data.update({k: updates[k] for k in ('radio_freq','radio_bw','radio_sf','radio_cr')})
            record_event('radio_configuration_changed', {'fields': sorted(updates)})
            return {'accepted': True, 'updated': result_data}
        if cmd.kind == 'channels':
            await self.refresh_channels()
            return {'channels': 'refreshed'}
        if cmd.kind in ('set_channel', 'delete_channel'):
            from meshcore import EventType
            idx = int(args['index'])
            if not 0 <= idx <= 7: raise ValueError('Invalid channel slot')
            if cmd.kind == 'delete_channel':
                response = await self.mesh.commands.set_channel(idx, '', bytes(16))
                if response.type == EventType.ERROR: raise RuntimeError('Radio rejected channel removal')
                record_event('channel_deleted', {'index': idx})
            else:
                name = args['name']
                sealed = args.get('sealed_key')
                requested = args.get('key_mode')
                if requested in ('public', 'hashtag', 'private'):
                    secret, mode = explicit_channel_key(requested, name, unseal_key(sealed) if sealed else None)
                elif requested not in (None, 'preserve'):
                    raise ValueError('Unknown channel key mode')
                elif sealed:
                    if requested == 'preserve':
                        raise ValueError('Preserve mode does not accept a replacement key')
                    secret, mode = unseal_key(sealed), 'custom'
                else:
                    old = await asyncio.wait_for(self.mesh.commands.get_channel(idx), timeout=12)
                    if old.type == EventType.ERROR:
                        raise RuntimeError('Cannot read current channel; cannot safely choose shared key')
                    old_payload = old.payload if isinstance(old.payload, dict) else {}
                    if requested == 'preserve' and not (old_payload.get('channel_name') or old_payload.get('name')):
                        raise ValueError('No existing channel to preserve')
                    secret, mode = select_channel_key(name, old_payload)
                if len(secret) != 16: raise ValueError('Channel secret must be exactly 16 bytes')
                response = await self.mesh.commands.set_channel(idx, name, secret)
                if response.type == EventType.ERROR: raise RuntimeError('Radio rejected channel update')
                record_event('channel_updated', {'index': idx, 'name': name, 'key_mode': mode})
            await self.refresh_channels()
            return {'accepted': True, 'index': idx}
        raise ValueError('Unsupported command')

    async def drain_commands(self):
        with Session.begin() as db:
            cmd = db.scalars(select(Command).where(Command.state == 'pending')
                             .order_by(Command.id).with_for_update(skip_locked=True).limit(1)).first()
            if cmd is None: return False
            ident = cmd.id
            cmd.state = 'running'
        try:
            result = await asyncio.wait_for(self.execute(cmd), timeout=45)
        except Exception as exc:
            log.exception('Command %s failed', ident)
            if cmd.kind == 'advert':
                record_event('outgoing_advert_failed', {'mode':'flood' if (cmd.args or {}).get('flood') else 'local'})
            with Session.begin() as db:
                row = db.get(Command, ident)
                row.state, row.error, row.finished = 'failed', ('Channel update failed; check collector logs' if cmd.kind in ('set_channel','delete_channel') else str(exc)[:1000]), utcnow()
                if cmd.kind in ('set_channel','delete_channel'): row.args = {}
        else:
            with Session.begin() as db:
                row = db.get(Command, ident)
                row.state, row.result, row.finished = 'complete', result, utcnow()
                if cmd.kind in ('set_channel','delete_channel'): row.args = {}
        return True

    async def run_session(self):
        await self.connect()
        last_contacts = last_stats = asyncio.get_running_loop().time()
        while True:
            if self.mesh and not getattr(self.mesh, 'is_connected', True):
                raise RuntimeError('Radio disconnected')
            drained = await self.drain_commands()
            now = asyncio.get_running_loop().time()
            if now - last_stats > 60:
                await self.poll_radio()
                last_stats = now
            if now - last_contacts > 300:
                await self.refresh_contacts()
                last_contacts = now
            status_set('worker_heartbeat', {'at': utcnow().isoformat(), 'mode': self.mode})
            if not drained: await asyncio.sleep(2)

    def alert_failure(self, reason):
        now = utcnow()
        if self.last_alert and now - self.last_alert < timedelta(minutes=15): return
        self.last_alert = now
        with Session.begin() as db:
            db.add(Alert(severity='critical', message=f'Collector offline: {reason}'[:400]))
        smtp_host = os.getenv('SMTP_HOST', '')
        recipient = os.getenv('ALERT_EMAIL', '')
        sender = os.getenv('SMTP_FROM', '')
        if smtp_host and recipient and sender:
            try:
                mail = EmailMessage()
                mail['Subject'] = 'MeshCore Station: radio collector offline'
                mail['From'] = sender
                mail['To'] = recipient
                mail.set_content(f'Collector offline at {now.isoformat()} UTC\n\nReason: {reason}\n')
                port = int(os.getenv('SMTP_PORT', '587'))
                with smtplib.SMTP(smtp_host, port, timeout=12) as smtp:
                    smtp.starttls()
                    if os.getenv('SMTP_USER'):
                        smtp.login(os.getenv('SMTP_USER'), os.getenv('SMTP_PASSWORD', ''))
                    smtp.send_message(mail)
            except Exception as exc:
                log.warning('SMTP alert delivery failed: %s', exc)

async def main():
    initialize()
    with Session.begin() as db:
        # Crash recovery for queued work; never replay a send (could duplicate RF messages).
        for cmd in db.scalars(select(Command).where(Command.state == 'running')).all():
            cmd.state, cmd.error, cmd.finished = 'failed', 'Collector restarted; not retried', utcnow()
            if cmd.kind in ('set_channel', 'delete_channel'): cmd.args = {}
    worker = Collector()
    while True:
        try:
            await worker.run_session()
        except asyncio.CancelledError:
            try:
                await worker.close()
            except Exception:
                log.exception('Collector shutdown cleanup failed')
            raise
        except Exception as exc:
            log.exception('Collector session failed')
            try:
                await worker.close()
            except Exception:
                log.exception('Collector recovery cleanup failed')
            try:
                status_set('radio', {'connected': False, 'mode': worker.mode, 'error': str(exc)[:300]})
                worker.alert_failure(str(exc))
            except Exception:
                log.exception('Unable to persist collector failure; retrying session')
            await asyncio.sleep(10)

if __name__ == '__main__': asyncio.run(main())
