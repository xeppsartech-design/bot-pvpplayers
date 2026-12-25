import asyncio
import json
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Union
from urllib.parse import quote

import aiohttp
import discord
from discord.ext import commands, tasks

from keep_alive import keep_alive

# ==========================================
# CONFIGURACIÓN GENERAL
# ==========================================
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "").strip()

BOT_STATUS_TEXT = "PvP Players Tierlist"
LIMITE_COLA_DEFAULT = 20
COOLDOWN_NORMAL_HORAS = 72
COOLDOWN_AFK_HORAS = 6
COOLDOWN_HT3_HORAS = 168
SYNC_PREMIUM_HORAS = 1

COLOR_CARMESI = discord.Color.from_rgb(237, 28, 64)
COLOR_ACTIVO = discord.Color.from_rgb(46, 204, 113)
COLOR_BLURPLE = discord.Color.from_rgb(88, 101, 242)

MODOS_CONFIG = [
    ("spearmace", "Spear Mace", ["spear-mace", "spearmace", "spear mace", "spear"]),
    ("dsmp", "DSMP", ["dsmp"]),
    ("nethpot", "NethPot", ["nethpot", "neth-pot", "neth pot", "neth"]),
    ("vanilla", "Crystal", ["crystal", "cpvp", "vanilla"]),
    ("sword", "Sword", ["sword"]),
    ("uhc", "UHC", ["uhc"]),
    ("axe", "Axe", ["axe"]),
    ("pot", "Pot", ["pot"]),
    ("smp", "SMP", ["smp"]),
    ("mace", "Mace", ["mace"]),
]

MODOS_PING_PANEL = [
    ("vanilla", "Crystal", "💎", 0),
    ("sword", "Sword", "⚔️", 0),
    ("nethpot", "NethPot", "🧪", 0),
    ("uhc", "UHC", "🍎", 0),
    ("axe", "Axe", "🪓", 0),
    ("pot", "Pot", "⚗️", 1),
    ("smp", "SMP", "🌍", 1),
    ("mace", "Mace", "🔨", 1),
    ("spearmace", "Spear Mace", "🔱", 1),
    ("dsmp", "DSMP", "🔥", 1),
]

MODOS_SUPABASE = {codigo: nombre for codigo, nombre, _ in MODOS_CONFIG}
ORDEN_MODOS = [codigo for codigo, _, _ in MODOS_CONFIG]
REGIONES_VALIDAS = ("SA", "NA", "EU", "AS", "OC")

TIERS_VALIDOS = [
    "HT1", "MT1", "LT1", "HT2", "MT2", "LT2",
    "HT3", "MT3", "LT3", "HT4", "MT4", "LT4", "HT5", "MT5", "LT5",
]

HIGH_TIERS = {"HT3", "LT2", "MT2", "HT2", "LT1", "MT1", "HT1"}
TIERS_REQUISITO_HT3 = {"LT3", "MT3", "HT3", "LT2", "MT2", "HT2", "LT1", "MT1", "HT1"}
TIERS_WAITLIST_SELECT = ["LT5", "MT5", "HT5", "LT4", "MT4", "HT4", "LT3", "MT3"]
REACCIONES_RESULTADO = ["👑", "🔥", "⚔️", "💀", "👏", "🎉"]

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.guilds = True

bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)

# ==========================================
# ESTADO EN MEMORIA + PERSISTENCIA (#bot-db)
# ==========================================
db_data = {
    "tester_roles": {}, "ping_roles": {}, "queue_limits": {},
    "cooldowns": {}, "banned": {}, "active_queues": {},
}

waitlists_abiertas = {}
tester_a_waitlist = {}
tests_activos = {}
ht3_creando: set[int] = set()
db_lock = asyncio.Lock()


def normalizar_region(region: str | None) -> str:
    txt = (region or "").strip().upper()
    if txt in REGIONES_VALIDAS:
        return txt
    return next((r for r in REGIONES_VALIDAS if r in txt), "NA")


def detectar_modalidad(nombre_canal: str):
    nombre = nombre_canal.lower()
    for codigo, display, keywords in MODOS_CONFIG:
        if any(k in nombre for k in keywords):
            return codigo, display
    return None, None


def buscar_rol_tester_auto(guild: discord.Guild, gamemode_id: str):
    if not gamemode_id:
        return None
    keywords = next((kws for cod, _, kws in MODOS_CONFIG if cod == gamemode_id), [])
    for rol in (r for r in guild.roles if "tester" in r.name.lower()):
        rname = rol.name.lower()
        if gamemode_id == "smp" and "dsmp" in rname:
            continue
        if gamemode_id == "pot" and "neth" in rname:
            continue
        if gamemode_id == "mace" and "spear" in rname:
            continue
        if any(k in rname for k in keywords):
            return rol
    return None


def obtener_roles_tester_modalidad(guild: discord.Guild, gamemode_id: str) -> list[discord.Role]:
    if not guild or not gamemode_id or gamemode_id not in MODOS_SUPABASE:
        return []
    roles_map: dict[int, discord.Role] = {}
    for ch_id_str, role_id in db_data.get("tester_roles", {}).items():
        try:
            ch = guild.get_channel(int(ch_id_str))
        except (ValueError, TypeError):
            continue
        if ch and detectar_modalidad(ch.name)[0] == gamemode_id:
            rol = guild.get_role(role_id)
            if rol:
                roles_map[rol.id] = rol
    rol_auto = buscar_rol_tester_auto(guild, gamemode_id)
    if rol_auto:
        roles_map[rol_auto.id] = rol_auto
    return list(roles_map.values())


def obtener_roles_supervision_ht3(guild: discord.Guild) -> list[discord.Role]:
    if not guild:
        return []
    patron_supervision = re.compile(
        r"\b(owner|sr\.?\s*mod|sr\.?\s*moderador|moderador|mod)\b",
        re.IGNORECASE,
    )
    return [
        rol for rol in guild.roles
        if not rol.is_default() and not rol.managed and patron_supervision.search(rol.name)
    ]


def buscar_rol_ping_modalidad(guild: discord.Guild, gamemode_id: str):
    if not guild or not gamemode_id:
        return None
    keywords = next((kws for cod, _, kws in MODOS_CONFIG if cod == gamemode_id), [])
    for rol in guild.roles:
        if rol.is_default() or rol.managed:
            continue
        rname = rol.name.lower()
        if "ping" not in rname:
            continue
        if gamemode_id == "smp" and "dsmp" in rname:
            continue
        if gamemode_id == "pot" and "neth" in rname:
            continue
        if gamemode_id == "mace" and "spear" in rname:
            continue
        if any(k in rname for k in keywords):
            return rol
    return None


def buscar_rol_ping_auto(guild: discord.Guild, gamemode_id: str):
    rol_modo = buscar_rol_ping_modalidad(guild, gamemode_id)
    if rol_modo:
        return rol_modo
    for rol in guild.roles:
        if rol.is_default() or rol.managed:
            continue
        rname = rol.name.lower()
        if "ping" in rname and ("waitlist" in rname or "queue" in rname):
            return rol
    return None


def obtener_rol_ping(guild: discord.Guild, channel: discord.TextChannel):
    clave = str(channel.id)
    if clave in db_data["ping_roles"]:
        rid = db_data["ping_roles"][clave]
        if rid == 0:
            return None
        rol = guild.get_role(rid)
        if rol:
            return rol
    modo_id, _ = detectar_modalidad(channel.name)
    return buscar_rol_ping_auto(guild, modo_id)


def obtener_limite_cola(channel_id: int) -> int:
    val = db_data["queue_limits"].get(str(channel_id))
    return val if isinstance(val, int) and val > 0 else LIMITE_COLA_DEFAULT


def extraer_tier_de_rol(nombre_rol: str) -> str | None:
    m = re.search(r"(?<![A-Z0-9])([HML]T[1-5])(?![A-Z0-9])", nombre_rol.upper())
    return m.group(1) if m else None


def rol_es_tier_de_modalidad(nombre_rol: str, gamemode_id: str) -> bool:
    if not gamemode_id:
        return False
    rname = nombre_rol.lower()
    if "tester" in rname or "overall" in rname or "ping" in rname:
        return False
    if not extraer_tier_de_rol(nombre_rol):
        return False
    if gamemode_id == "smp" and "dsmp" in rname:
        return False
    if gamemode_id == "pot" and "neth" in rname:
        return False
    if gamemode_id == "mace" and "spear" in rname:
        return False
    keywords = next((kws for cod, _, kws in MODOS_CONFIG if cod == gamemode_id), [])
    return any(re.search(rf"(?<![a-z0-9]){re.escape(k)}(?![a-z0-9])", rname) for k in keywords)


def obtener_modalidades_ht3_plus(guild: discord.Guild, member: discord.Member) -> list[tuple[str, str, str]]:
    if not isinstance(member, discord.Member):
        return []
    encontradas, vistas = [], set()
    for rol in member.roles:
        if rol.is_default():
            continue
        rname = rol.name.lower()
        if "tester" in rname or "ping" in rname:
            continue
        if extraer_tier_de_rol(rol.name) not in TIERS_REQUISITO_HT3:
            continue
        modo_match = next(
            ((cod, nom) for cod, nom in MODOS_SUPABASE.items() if rol_es_tier_de_modalidad(rol.name, cod)),
            None,
        )
        if modo_match:
            gm_id, gm_display = modo_match
            if gm_id not in vistas:
                vistas.add(gm_id)
                encontradas.append((gm_id, gm_display, rol.name))
        else:
            clave = f"rol:{rol.id}"
            if clave not in vistas:
                vistas.add(clave)
                encontradas.append((f"rol_{rol.id}", rol.name, rol.name))
    encontradas.sort(key=lambda x: ORDEN_MODOS.index(x[0]) if x[0] in ORDEN_MODOS else 999)
    return encontradas


async def actualizar_rol_tier_modalidad(
    guild: discord.Guild, miembro: discord.Member | None, gamemode_id: str, tier_nuevo: str
) -> str:
    nombre_modo = MODOS_SUPABASE.get(gamemode_id, gamemode_id)
    rol_nuevo = next(
        (r for r in guild.roles if rol_es_tier_de_modalidad(r.name, gamemode_id) and extraer_tier_de_rol(r.name) == tier_nuevo),
        None,
    )
    if not rol_nuevo:
        return f"ℹ️ No existe un rol para **{tier_nuevo} {nombre_modo}** en el servidor (ej: `{tier_nuevo} {nombre_modo}`)."
    if not miembro:
        return f"ℹ️ El jugador no está en el servidor para asignarle {rol_nuevo.mention}."

    ya_tenia = rol_nuevo in miembro.roles
    roles_viejos = [r for r in miembro.roles if r.id != rol_nuevo.id and rol_es_tier_de_modalidad(r.name, gamemode_id)]
    roles_unranked = [r for r in miembro.roles if r.id != rol_nuevo.id and "unranked" in r.name.lower()]
    roles_a_quitar = list({r.id: r for r in (roles_viejos + roles_unranked)}.values())

    try:
        if roles_a_quitar:
            await miembro.remove_roles(*roles_a_quitar, reason=f"Actualización de tier en {nombre_modo} a {tier_nuevo}")
        if not ya_tenia:
            await miembro.add_roles(rol_nuevo, reason=f"Tier {tier_nuevo} en {nombre_modo}")
    except discord.Forbidden:
        return f"⚠️ No pude actualizar {rol_nuevo.mention} (sube el rol del bot por encima de los roles de tier y Unranked)."
    except Exception as e:
        return f"⚠️ Error actualizando roles: `{e}`"

    if roles_a_quitar:
        return f"🏅 Rol actualizado en **{nombre_modo}**: {', '.join(r.mention for r in roles_a_quitar)} → {rol_nuevo.mention}."
    return f"🏅 Mantiene el rol {rol_nuevo.mention}." if ya_tenia else f"🏅 Rol {rol_nuevo.mention} asignado."


async def quitar_rol_tier_modalidad(guild: discord.Guild, miembro: discord.Member | None, gamemode_id: str) -> str:
    nombre_modo = MODOS_SUPABASE.get(gamemode_id, gamemode_id)
    if not miembro:
        return ""
    roles_viejos = [r for r in miembro.roles if rol_es_tier_de_modalidad(r.name, gamemode_id)]
    if not roles_viejos:
        return f"ℹ️ No tenía rol de tier en **{nombre_modo}**."
    try:
        await miembro.remove_roles(*roles_viejos, reason=f"Tier eliminado en {nombre_modo}")
        return f"🏅 Rol retirado en **{nombre_modo}**: {', '.join(r.mention for r in roles_viejos)}."
    except discord.Forbidden:
        return "⚠️ No pude retirar el rol en Discord (revisa la jerarquía del bot)."
    except Exception as e:
        return f"⚠️ Error retirando rol: `{e}`"


def buscar_canal_por_nombre(guild: discord.Guild, palabra: str, excluir: str = None):
    palabra = palabra.lower()
    excluir = excluir.lower() if excluir else None
    for ch in guild.text_channels:
        cname = ch.name.lower()
        if palabra in cname and (not excluir or excluir not in cname):
            return ch
    return None


def buscar_canal_high_results(guild: discord.Guild):
    for ch in guild.text_channels:
        cname = ch.name.lower()
        if ("high" in cname or "higth" in cname) and "result" in cname:
            return ch
    return None


def buscar_rol_high_results(guild: discord.Guild):
    for rol in guild.roles:
        rname = rol.name.lower()
        if ("high" in rname or "higth" in rname) and "result" in rname:
            return rol
    return None


def formatear_combates_ht3(texto_raw: str) -> str:
    salida = []
    for linea in texto_raw.splitlines():
        l = linea.strip()
        if not l:
            salida.append("")
            continue
        low = l.lower()
        if l.endswith(":") or "fight" in low or "pelea" in low or "ronda" in low:
            salida.append(f"__**{l.strip('*_')}**__")
        else:
            salida.append(f"> {l.lstrip('> ').strip()}")
    return "\n".join(salida).strip()


def formatear_nombre_tier(codigo: str | None) -> str:
    if not codigo:
        return "Unranked"
    c = codigo.strip().upper()
    if len(c) == 3 and c[0] in ("H", "M", "L") and c[1] == "T" and c[2].isdigit():
        return f"{ {'H': 'High', 'M': 'Mid', 'L': 'Low'}[c[0]] } Tier {c[2]}"
    return c


def es_staff(member: discord.Member) -> bool:
    perms = member.guild_permissions
    return perms.administrator or perms.manage_channels


def es_tester_de_canal(member: discord.Member, waitlist_channel_id: int) -> bool:
    if es_staff(member):
        return True
    role_id = db_data["tester_roles"].get(str(waitlist_channel_id))
    return bool(role_id and any(r.id == role_id for r in member.roles))


def obtener_rol_tester(guild: discord.Guild, channel: discord.TextChannel):
    role_id = db_data["tester_roles"].get(str(channel.id))
    if role_id:
        rol = guild.get_role(role_id)
        if rol:
            return rol
    modo_id, _ = detectar_modalidad(channel.name)
    rol_auto = buscar_rol_tester_auto(guild, modo_id)
    if rol_auto:
        db_data["tester_roles"][str(channel.id)] = rol_auto.id
    return rol_auto


def parsear_topic(topic: str | None) -> dict:
    datos = {}
    if not topic:
        return datos
    for parte in topic.split("|"):
        if "=" in parte:
            k, v = parte.split("=", 1)
            datos[k.strip()] = v.strip()
    return datos


def construir_topic(datos: dict) -> str:
    return "|".join(f"{k}={v}" for k, v in datos.items())


async def cargar_db(guild: discord.Guild):
    canal_db = buscar_canal_por_nombre(guild, "bot-db")
    if not canal_db:
        return
    try:
        async for msg in canal_db.history(limit=15):
            if msg.author == bot.user and msg.content.startswith("```json"):
                cargado = json.loads(msg.content.replace("```json", "").replace("```", "").strip())
                for clave in ("tester_roles", "ping_roles", "queue_limits", "cooldowns", "banned", "active_queues"):
                    if isinstance(cargado.get(clave), dict):
                        db_data[clave].update(cargado[clave])
                return
    except Exception as e:
        print(f"⚠️ Error leyendo #bot-db: {e}")


async def guardar_db(guild: discord.Guild):
    canal_db = buscar_canal_por_nombre(guild, "bot-db")
    if not canal_db:
        return
    async with db_lock:
        ahora = datetime.now(timezone.utc)
        limpios = {}
        for k, iso_str in db_data["cooldowns"].items():
            try:
                if datetime.fromisoformat(iso_str) > ahora:
                    limpios[k] = iso_str
            except Exception:
                pass
        db_data["cooldowns"] = limpios

        colas_guardadas = {
            str(wl_id): {"q": est["queue"], "tc": est["tester_channel_id"], "pm": est.get("ping_msg_id")}
            for wl_id, est in list(waitlists_abiertas.items())
            if guild.get_channel(wl_id)
        }
        db_data["active_queues"] = colas_guardadas

        payload = f"```json\n{json.dumps(db_data, ensure_ascii=False, separators=(',', ':'))}\n```"
        if len(payload) > 1990:
            copia = dict(db_data)
            copia["active_queues"] = {}
            payload = f"```json\n{json.dumps(copia, ensure_ascii=False, separators=(',', ':'))}\n```"

        try:
            async for msg in canal_db.history(limit=10):
                if msg.author == bot.user and msg.content.startswith("```json"):
                    await msg.edit(content=payload)
                    return
            await canal_db.send(payload)
        except Exception as e:
            print(f"⚠️ Error guardando en #bot-db: {e}")


async def restaurar_estado_servidor(guild: discord.Guild):
    cambio_db = False
    for wl_id_str, info in list(db_data.get("active_queues", {}).items()):
        try:
            wl_id, tc_id = int(wl_id_str), int(info.get("tc", 0))
        except (ValueError, TypeError):
            db_data["active_queues"].pop(wl_id_str, None)
            cambio_db = True
            continue
        wl_ch, t_ch = guild.get_channel(wl_id), guild.get_channel(tc_id)
        if wl_ch and t_ch:
            waitlists_abiertas[wl_id] = {
                "queue": [uid for uid in info.get("q", []) if guild.get_member(uid)],
                "tester_channel_id": t_ch.id,
                "ping_msg_id": info.get("pm"),
            }
            tester_a_waitlist[t_ch.id] = wl_id
        else:
            db_data["active_queues"].pop(wl_id_str, None)
            cambio_db = True

    for ch in guild.text_channels:
        if ch.name.startswith("testers-") and ch.id not in tester_a_waitlist:
            topic = parsear_topic(ch.topic)
            if "waitlist_id" in topic:
                try:
                    wl_id = int(topic["waitlist_id"])
                except ValueError:
                    continue
                if guild.get_channel(wl_id) and wl_id not in waitlists_abiertas:
                    waitlists_abiertas[wl_id] = {"queue": [], "tester_channel_id": ch.id, "ping_msg_id": None}
                    tester_a_waitlist[ch.id] = wl_id
                    cambio_db = True
        if ch.name.startswith("test-"):
            obtener_datos_test(ch)

    if cambio_db:
        await guardar_db(guild)


def obtener_cooldown(user_id: int, gamemode_id: str):
    clave = f"{user_id}:{gamemode_id}"
    iso_str = db_data["cooldowns"].get(clave)
    if not iso_str:
        return None
    try:
        fin = datetime.fromisoformat(iso_str)
        if fin > datetime.now(timezone.utc):
            return fin
    except Exception:
        pass
    db_data["cooldowns"].pop(clave, None)
    return None


async def aplicar_cooldown(guild: discord.Guild, user_id: int, gamemode_id: str, horas: int):
    fin = datetime.now(timezone.utc) + timedelta(hours=horas)
    db_data["cooldowns"][f"{user_id}:{gamemode_id}"] = fin.isoformat()
    await guardar_db(guild)
    return fin


def usuario_tiene_ht3_abierto(guild: discord.Guild | None, user_id: int) -> discord.TextChannel | None:
    if not guild:
        return None
    for ch in guild.text_channels:
        if ch.name.startswith("ht3-") and parsear_topic(ch.topic).get("uid") == str(user_id):
            return ch
    return None


async def enviar_log(guild: discord.Guild, titulo: str, descripcion: str, color=COLOR_BLURPLE):
    canal_logs = buscar_canal_por_nombre(guild, "logs-tests")
    if not canal_logs:
        return
    try:
        await canal_logs.send(
            embed=discord.Embed(title=titulo, description=descripcion, color=color, timestamp=datetime.now(timezone.utc))
        )
    except Exception:
        pass


# ==========================================
# API DE MOJANG (DETECCIÓN AUTOMÁTICA PREMIUM)
# ==========================================
async def consultar_mojang_por_nick(session: aiohttp.ClientSession, nick: str):
    url = f"https://api.mojang.com/users/profiles/minecraft/{quote(nick, safe='')}"
    try:
        async with session.get(url) as resp:
            if resp.status == 200:
                data = await resp.json()
                if data.get("id") and data.get("name"):
                    return data["id"].replace("-", "").lower(), data["name"]
    except Exception as e:
        print(f"⚠️ Error consultando Mojang por nick ({nick}): {e}")
    return None, None


async def consultar_mojang_por_uuid(session: aiohttp.ClientSession, mc_uuid: str):
    uuid_limpio = mc_uuid.replace("-", "").lower()
    for url in (
        f"https://sessionserver.mojang.com/session/minecraft/profile/{uuid_limpio}",
        f"https://api.minecraftservices.com/minecraft/profile/lookup/{uuid_limpio}",
    ):
        try:
            async with session.get(url) as resp:
                if resp.status == 200:
                    nombre = (await resp.json()).get("name")
                    if nombre:
                        return nombre, False
                elif resp.status == 429:
                    return None, True
        except Exception as e:
            print(f"⚠️ Error consultando Mojang por UUID ({uuid_limpio}): {e}")
    return None, False


# ==========================================
# SUPABASE: REGISTRO + TIERS + AUTO-SYNC PREMIUM
# ==========================================
def headers_supabase(prefer: str = None) -> dict:
    h = {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}", "Content-Type": "application/json"}
    if prefer:
        h["Prefer"] = prefer
    return h


def escapar_ilike(texto: str) -> str:
    return texto.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def obtener_registro_supabase(user_id: int, refrescar_mojang: bool = False, timeout_seg: float = 12.0):
    if not SUPABASE_URL or not SUPABASE_KEY:
        return None
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout_seg)) as session:
            async with session.get(
                f"{SUPABASE_URL}/rest/v1/discord_profiles?discord_id=eq.{user_id}&select=discord_id,username,region,mc_uuid,is_premium",
                headers=headers_supabase(),
            ) as resp:
                if resp.status != 200:
                    return None
                filas = await resp.json()
                if not filas:
                    return None
                perfil = filas[0]

            if refrescar_mojang and perfil.get("is_premium") and perfil.get("mc_uuid"):
                nick_actual, limitado = await consultar_mojang_por_uuid(session, perfil["mc_uuid"])
                if not limitado and nick_actual and nick_actual != perfil["username"]:
                    if await aplicar_cambio_nick_uuid(session, perfil["mc_uuid"], perfil["username"], nick_actual):
                        perfil["username"] = nick_actual
            return perfil
    except Exception as e:
        print(f"⚠️ Error leyendo discord_profiles: {e}")
    return None


async def buscar_jugador_supabase(session, user_id: int = None, nick: str = None, mc_uuid: str = None):
    por_discord = por_uuid = por_nick = None
    if user_id is not None:
        async with session.get(
            f"{SUPABASE_URL}/rest/v1/players?discord_id=eq.{user_id}&select=id,username,region,discord_id,mc_uuid,is_premium",
            headers=headers_supabase(),
        ) as resp:
            if resp.status == 200:
                filas = await resp.json()
                if filas:
                    por_discord = filas[0]
    if mc_uuid:
        async with session.get(
            f"{SUPABASE_URL}/rest/v1/players?mc_uuid=eq.{quote(mc_uuid, safe='')}&select=id,username,region,discord_id,mc_uuid,is_premium",
            headers=headers_supabase(),
        ) as resp:
            if resp.status == 200:
                filas = await resp.json()
                if filas:
                    por_uuid = filas[0]
    if nick:
        async with session.get(
            f"{SUPABASE_URL}/rest/v1/players?username=ilike.{quote(escapar_ilike(nick), safe='')}&select=id,username,region,discord_id,mc_uuid,is_premium",
            headers=headers_supabase(),
        ) as resp:
            if resp.status == 200:
                filas = await resp.json()
                if filas:
                    por_nick = filas[0]
    return por_discord, por_uuid, por_nick


async def aplicar_cambio_nick_uuid(session: aiohttp.ClientSession, mc_uuid: str, nick_viejo: str, nick_nuevo: str) -> bool:
    headers_rep = headers_supabase(prefer="return=representation")
    ahora_iso = datetime.now(timezone.utc).isoformat()
    ok_algo = False
    async with session.patch(
        f"{SUPABASE_URL}/rest/v1/players?mc_uuid=eq.{quote(mc_uuid, safe='')}",
        headers=headers_rep, json={"username": nick_nuevo},
    ) as resp:
        if resp.status in (200, 201, 204):
            ok_algo = True
    async with session.patch(
        f"{SUPABASE_URL}/rest/v1/discord_profiles?mc_uuid=eq.{quote(mc_uuid, safe='')}",
        headers=headers_rep, json={"username": nick_nuevo, "updated_at": ahora_iso},
    ) as resp:
        if resp.status in (200, 201, 204):
            ok_algo = True
    return ok_algo


async def sincronizar_nicks_premium(guild_log: discord.Guild = None):
    if not SUPABASE_URL or not SUPABASE_KEY:
        return 0, [], "Falta configurar SUPABASE_KEY."
    mapa_uuids, cambios = {}, []
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as session:
            for tabla in ("discord_profiles", "players"):
                async with session.get(
                    f"{SUPABASE_URL}/rest/v1/{tabla}?is_premium=eq.true&mc_uuid=not.is.null&select=username,mc_uuid,discord_id",
                    headers=headers_supabase(),
                ) as resp:
                    if resp.status == 200:
                        for f in await resp.json():
                            u = f.get("mc_uuid")
                            if u and u not in mapa_uuids:
                                mapa_uuids[u] = {"username": f.get("username", ""), "discord_id": f.get("discord_id")}

            revisados = 0
            for mc_uuid, info in mapa_uuids.items():
                nick_actual, limitado = await consultar_mojang_por_uuid(session, mc_uuid)
                revisados += 1
                if limitado:
                    break
                if nick_actual and nick_actual != info["username"]:
                    if await aplicar_cambio_nick_uuid(session, mc_uuid, info["username"], nick_actual):
                        cambios.append((info["username"], nick_actual, info.get("discord_id")))
                await asyncio.sleep(0.6)

        if cambios:
            destinos = [guild_log] if guild_log else list(bot.guilds)
            texto = "\n".join(f"• `{v}` → **`{n}`**" + (f" (<@{d}>)" if d else "") for v, n, d in cambios)
            for g in destinos:
                if g:
                    await enviar_log(
                        g, "💎 Sincronización Automática de Nicks Premium",
                        f"Se actualizaron **{len(cambios)}** nick(s) en la página web desde Mojang:\n\n{texto}",
                        color=discord.Color.teal(),
                    )
        return revisados, cambios, None
    except Exception as e:
        return 0, cambios, str(e)


async def registrar_o_actualizar_perfil(user_id: int, nick: str, region: str):
    if not SUPABASE_URL or not SUPABASE_KEY:
        return False, "⚠️ El bot no tiene configurado `SUPABASE_KEY` en Render.", False, nick, None
    region = normalizar_region(region)
    discord_str = str(user_id)
    headers_rep = headers_supabase(prefer="return=representation")
    headers_upsert = headers_supabase(prefer="resolution=merge-duplicates,return=representation")
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.get(
                f"{SUPABASE_URL}/rest/v1/discord_profiles?discord_id=eq.{discord_str}&select=username,region,mc_uuid,is_premium",
                headers=headers_supabase(),
            ) as resp:
                if resp.status != 200:
                    return (
                        False,
                        f"⚠️ No pude verificar tu registro previo ({resp.status}). Intenta de nuevo en unos segundos.",
                        False, nick, None,
                    )
                propios = await resp.json()
                if propios:
                    p = propios[0]
                    es_prem_act = bool(p.get("is_premium"))
                    detalle_tipo = (
                        "Tu cuenta **Premium** ya está vinculada permanentemente.\nSi cambias de nick en Minecraft, se actualizará sola en la web."
                        if es_prem_act
                        else "Tu cuenta **No-Premium** ya quedó registrada de forma permanente.\nNo puedes volver a rellenar el formulario para cambiarla."
                    )
                    return (
                        False,
                        f"🔒 Ya tienes un registro activo como **`{p.get('username', nick)}`** (`{p.get('region', region)}`).\n"
                        f"{detalle_tipo}\n*(Si cometiste un error al escribir tu nick, contacta al Staff para revisión).*",
                        es_prem_act, p.get("username", nick), p.get("mc_uuid"),
                    )

            mc_uuid, nick_oficial = await consultar_mojang_por_nick(session, nick)
            es_premium = bool(mc_uuid)
            if es_premium:
                nick = nick_oficial
                async with session.get(
                    f"{SUPABASE_URL}/rest/v1/discord_profiles?mc_uuid=eq.{quote(mc_uuid, safe='')}&select=discord_id,username",
                    headers=headers_supabase(),
                ) as resp:
                    if resp.status == 200:
                        for f in await resp.json():
                            if f.get("discord_id") != discord_str:
                                return False, f"❌ La cuenta Premium **`{nick}`** ya está vinculada a otro usuario (<@{f['discord_id']}>).", False, nick, None

            async with session.get(
                f"{SUPABASE_URL}/rest/v1/discord_profiles?username=ilike.{quote(escapar_ilike(nick), safe='')}&select=discord_id,username",
                headers=headers_supabase(),
            ) as resp:
                if resp.status != 200:
                    return False, f"⚠️ Error consultando registros ({resp.status}): `{(await resp.text())[:180]}`", False, nick, None
                for fila in await resp.json():
                    if fila.get("discord_id") != discord_str:
                        return False, f"❌ El nick **`{nick}`** ya está registrado por otro usuario (<@{fila['discord_id']}>).", False, nick, None

            por_discord, por_uuid, por_nick = await buscar_jugador_supabase(session, user_id, nick, mc_uuid=mc_uuid)
            if por_uuid and por_uuid.get("discord_id") and por_uuid.get("discord_id") != discord_str:
                return False, f"❌ La cuenta Premium **`{nick}`** ya pertenece a otro perfil en la web (<@{por_uuid['discord_id']}>).", False, nick, None
            if por_nick:
                dueno = por_nick.get("discord_id")
                if dueno and dueno != discord_str:
                    return False, f"❌ El nick **`{nick}`** ya pertenece a otro perfil en la web (<@{dueno}>).", False, nick, None
                if por_discord and por_nick["id"] != por_discord["id"] and not dueno:
                    return False, f"⚠️ Ya existe un perfil antiguo en la web con el nick `{nick}` sin Discord vinculado.", False, nick, None

            async with session.post(
                f"{SUPABASE_URL}/rest/v1/discord_profiles?on_conflict=discord_id",
                headers=headers_upsert,
                json={
                    "discord_id": discord_str, "username": nick, "region": region,
                    "mc_uuid": mc_uuid, "is_premium": es_premium,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                },
            ) as resp:
                if resp.status not in (200, 201):
                    return False, f"⚠️ Error guardando registro ({resp.status}): `{(await resp.text())[:180]}`", False, nick, None

            nota_web = ""
            objetivo = por_discord or (por_uuid if (por_uuid and not por_uuid.get("discord_id")) else None)
            if not objetivo and por_nick and not por_nick.get("discord_id"):
                objetivo = por_nick
            if objetivo:
                nick_viejo = objetivo.get("username", "")
                async with session.patch(
                    f"{SUPABASE_URL}/rest/v1/players?id=eq.{objetivo['id']}",
                    headers=headers_rep,
                    json={"username": nick, "region": region, "discord_id": discord_str, "mc_uuid": mc_uuid, "is_premium": es_premium},
                ) as resp:
                    if resp.status in (200, 201, 204):
                        nota_web = (
                            f"\n• **Web:** perfil actualizado de `{nick_viejo}` a `{nick}`."
                            if (nick_viejo and nick_viejo.lower() != nick.lower())
                            else "\n• **Web:** perfil sincronizado."
                        )

        tipo_txt = "Premium *(permanente • Auto-Sync activo)*" if es_premium else "No-Premium *(registro único y permanente)*"
        return True, f"• **Username:** `{nick}`\n• **Región:** `{region}`\n• **Cuenta:** {tipo_txt}{nota_web}", es_premium, nick, mc_uuid
    except Exception as e:
        return False, f"⚠️ Error de conexión con Supabase: `{e}`", False, nick, None


async def obtener_tier_previo_supabase(user_id: int, nick: str, gamemode_id: str, mc_uuid: str = None):
    if not SUPABASE_URL or not SUPABASE_KEY:
        return None
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            por_discord, por_uuid, por_nick = await buscar_jugador_supabase(session, user_id, nick, mc_uuid=mc_uuid)
            jugador = por_discord or por_uuid
            if not jugador and por_nick and (not por_nick.get("discord_id") or por_nick.get("discord_id") == str(user_id)):
                jugador = por_nick
            if not jugador:
                return None
            async with session.get(
                f"{SUPABASE_URL}/rest/v1/player_tiers?player_id=eq.{jugador['id']}&gamemode_id=eq.{quote(gamemode_id, safe='')}&select=tier_code",
                headers=headers_supabase(),
            ) as resp:
                if resp.status == 200:
                    tiers_res = await resp.json()
                    if tiers_res:
                        return tiers_res[0].get("tier_code")
    except Exception as e:
        print(f"⚠️ No se pudo leer tier anterior en Supabase: {e}")
    return None


async def guardar_tier_supabase(
    user_id: int, nick: str, region: str, gamemode_id: str, tier_code: str,
    mc_uuid: str = None, is_premium: bool = False,
):
    if not SUPABASE_URL or not SUPABASE_KEY:
        return False, "⚠️ Falta configurar `SUPABASE_KEY` en Render (no se actualizó la web)."
    region = normalizar_region(region)
    discord_str = str(user_id)
    headers_rep = headers_supabase(prefer="return=representation")
    headers_upsert = headers_supabase(prefer="resolution=merge-duplicates,return=representation")
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            por_discord, por_uuid, por_nick = await buscar_jugador_supabase(session, user_id, nick, mc_uuid=mc_uuid)
            nota_cambio = ""
            if por_uuid and por_uuid.get("discord_id") and por_uuid.get("discord_id") != discord_str:
                return False, f"⚠️ Esa cuenta Premium ya pertenece a otro usuario (<@{por_uuid['discord_id']}>)."

            existente = por_discord or por_uuid
            if existente:
                if por_nick and por_nick["id"] != existente["id"]:
                    dueno = por_nick.get("discord_id")
                    return False, (
                        f"⚠️ El nick `{nick}` ya pertenece a otro usuario (<@{dueno}>)."
                        if dueno
                        else f"⚠️ Ya existe un registro antiguo con el nick `{nick}` sin Discord vinculado."
                    )
                player_id = existente["id"]
                nick_anterior = existente.get("username", "")
                async with session.patch(
                    f"{SUPABASE_URL}/rest/v1/players?id=eq.{player_id}",
                    headers=headers_rep,
                    json={"username": nick, "region": region, "discord_id": discord_str, "mc_uuid": mc_uuid, "is_premium": is_premium},
                ) as resp:
                    if resp.status not in (200, 201, 204):
                        return False, f"⚠️ Error al actualizar jugador ({resp.status}): `{(await resp.text())[:180]}`"
                if nick_anterior and nick_anterior.lower() != nick.lower():
                    nota_cambio = f" *(nick actualizado: `{nick_anterior}` → `{nick}`)*"
            elif por_nick:
                dueno = por_nick.get("discord_id")
                if dueno and dueno != discord_str:
                    return False, f"⚠️ El nick `{nick}` ya está vinculado a otro usuario (<@{dueno}>)."
                player_id = por_nick["id"]
                async with session.patch(
                    f"{SUPABASE_URL}/rest/v1/players?id=eq.{player_id}",
                    headers=headers_rep,
                    json={"username": nick, "region": region, "discord_id": discord_str, "mc_uuid": mc_uuid, "is_premium": is_premium},
                ) as resp:
                    if resp.status not in (200, 201, 204):
                        return False, f"⚠️ Error al vincular jugador ({resp.status}): `{(await resp.text())[:180]}`"
            else:
                async with session.post(
                    f"{SUPABASE_URL}/rest/v1/players",
                    headers=headers_rep,
                    json={"username": nick, "region": region, "discord_id": discord_str, "mc_uuid": mc_uuid, "is_premium": is_premium},
                ) as resp:
                    if resp.status not in (200, 201):
                        return False, f"⚠️ Error al crear jugador ({resp.status}): `{(await resp.text())[:180]}`"
                    filas = await resp.json()
                    if not filas:
                        return False, "⚠️ Supabase no devolvió el ID del jugador."
                    player_id = filas[0]["id"]

            async with session.post(
                f"{SUPABASE_URL}/rest/v1/player_tiers?on_conflict=player_id,gamemode_id",
                headers=headers_upsert,
                json={
                    "player_id": player_id, "gamemode_id": gamemode_id, "tier_code": tier_code,
                    "is_retired": False, "tested_at": datetime.now(timezone.utc).isoformat(),
                },
            ) as resp:
                if resp.status not in (200, 201):
                    return False, f"⚠️ Error Supabase (player_tiers {resp.status}): `{(await resp.text())[:180]}`"

        return True, f"🌐 Web actualizada: `{nick}` → **`{tier_code}`** en **{MODOS_SUPABASE.get(gamemode_id, gamemode_id)}**{nota_cambio}."
    except Exception as e:
        return False, f"⚠️ Error de conexión con Supabase: `{e}`"


async def actualizar_retiro_supabase(user_id: int, gamemode_id: str, retirado: bool, nick: str = None, mc_uuid: str = None):
    if not SUPABASE_URL or not SUPABASE_KEY:
        return False, "⚠️ Falta configurar `SUPABASE_KEY` en Render."
    nombre_modo = MODOS_SUPABASE.get(gamemode_id, gamemode_id)
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            por_discord, por_uuid, por_nick = await buscar_jugador_supabase(session, user_id=user_id, nick=nick, mc_uuid=mc_uuid)
            jugador = por_discord or por_uuid or por_nick
            if not jugador:
                return False, "⚠️ No encontré a este jugador en la base de datos de la web."
            async with session.patch(
                f"{SUPABASE_URL}/rest/v1/player_tiers?player_id=eq.{jugador['id']}&gamemode_id=eq.{quote(gamemode_id, safe='')}",
                headers=headers_supabase(prefer="return=representation"), json={"is_retired": retirado},
            ) as resp:
                if resp.status not in (200, 201):
                    return False, f"⚠️ Error en Supabase ({resp.status}): `{(await resp.text())[:180]}`"
                filas = await resp.json()
                if not filas:
                    return False, f"ℹ️ `{jugador['username']}` no tiene un tier guardado en **{nombre_modo}**."
                return True, f"🌐 `{jugador['username']}` (`{filas[0].get('tier_code', '')}` en **{nombre_modo}**) pasó a estado {'**Retirado**' if retirado else '**Activo**'}."
    except Exception as e:
        return False, f"⚠️ Error de conexión con Supabase: `{e}`"


async def eliminar_tier_supabase(user_id: int, gamemode_id: str, nick: str = None, mc_uuid: str = None):
    if not SUPABASE_URL or not SUPABASE_KEY:
        return False, "⚠️ Falta configurar `SUPABASE_KEY` en Render."
    nombre_modo = MODOS_SUPABASE.get(gamemode_id, gamemode_id)
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            por_discord, por_uuid, por_nick = await buscar_jugador_supabase(session, user_id=user_id, nick=nick, mc_uuid=mc_uuid)
            jugador = por_discord or por_uuid or por_nick
            if not jugador:
                return False, "⚠️ No encontré a este jugador en la base de datos de la web."
            async with session.delete(
                f"{SUPABASE_URL}/rest/v1/player_tiers?player_id=eq.{jugador['id']}&gamemode_id=eq.{quote(gamemode_id, safe='')}",
                headers=headers_supabase(prefer="return=representation"),
            ) as resp:
                if resp.status not in (200, 201, 204):
                    return False, f"⚠️ Error eliminando en Supabase ({resp.status}): `{(await resp.text())[:180]}`"
                filas = await resp.json() if resp.status != 204 else []
                if not filas:
                    return False, f"ℹ️ `{jugador['username']}` no tenía un tier registrado en **{nombre_modo}**."
                return True, f"🗑️ Tier `{filas[0].get('tier_code', '')}` en **{nombre_modo}** eliminado de la web para `{jugador['username']}`."
    except Exception as e:
        return False, f"⚠️ Error de conexión con Supabase: `{e}`"


async def obtener_perfil_completo_supabase(user_id: int = None, nick_busqueda: str = None):
    if not SUPABASE_URL or not SUPABASE_KEY:
        return None
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            perfil_disc = None
            if user_id is not None:
                async with session.get(
                    f"{SUPABASE_URL}/rest/v1/discord_profiles?discord_id=eq.{user_id}&select=discord_id,username,region,mc_uuid,is_premium",
                    headers=headers_supabase(),
                ) as resp:
                    if resp.status == 200:
                        filas = await resp.json()
                        if filas:
                            perfil_disc = filas[0]

            nick_ref = perfil_disc["username"] if perfil_disc else nick_busqueda
            uuid_ref = perfil_disc.get("mc_uuid") if perfil_disc else None
            por_discord, por_uuid, por_nick = await buscar_jugador_supabase(session, user_id=user_id, nick=nick_ref, mc_uuid=uuid_ref)
            jugador = por_discord or por_uuid or por_nick
            if not jugador and not perfil_disc:
                return None

            tiers_res = []
            if jugador:
                async with session.get(
                    f"{SUPABASE_URL}/rest/v1/player_tiers?player_id=eq.{jugador['id']}&select=gamemode_id,tier_code,is_retired,tested_at",
                    headers=headers_supabase(),
                ) as resp:
                    if resp.status == 200:
                        tiers_res = await resp.json()

            base = jugador or perfil_disc
            return {
                "username": base.get("username", "Desconocido"),
                "region": base.get("region") or (perfil_disc.get("region") if perfil_disc else "N/A"),
                "mc_uuid": base.get("mc_uuid") or (perfil_disc.get("mc_uuid") if perfil_disc else None),
                "is_premium": bool(base.get("is_premium") or (perfil_disc.get("is_premium") if perfil_disc else False)),
                "discord_id": base.get("discord_id") or (str(user_id) if user_id else None),
                "tiers": tiers_res,
            }
    except Exception as e:
        print(f"⚠️ Error consultando perfil completo en Supabase: {e}")
    return None


# ==========================================
# EMBEDS Y UTILIDADES DE SALAS
# ==========================================
def embed_panel_registro(guild: discord.Guild = None) -> discord.Embed:
    return discord.Embed(
        title="📝 Registro de Evaluación",
        description=(
            "\u200b\n"
            "Al verificar tu cuenta, quedarás habilitado para entrar a cualquier canal de waitlist.\n"
            "Las cuentas Premium se detectan automáticamente y actualizan su nick solas en la web.\n"
            "Si obtienes **HT3 o superior**, tu resultado se publicará en **High Results**.\n\n"
            "• **Región:** escribe **solo una** región válida (`SA`, `NA`, `EU`, `AS`, `OC`).\n\n"
            "• **Username:** debe ser el nick exacto de la cuenta de Minecraft con la que harás el test.\n\n"
            "⚠️ **REGISTRO ÚNICO Y PERMANENTE:** una vez enviado el formulario, **NO podrás volver a registrarte** "
            "(aplica tanto para cuentas **Premium** como **No-Premium**). Escribe tu nick exacto.\n\n"
            "🛑 **Proporcionar información falsa resultará en un test denegado.**"
        ),
        color=COLOR_CARMESI,
    )


def embed_panel_pings() -> discord.Embed:
    return discord.Embed(
        title="🔔 Notificaciones de Waitlist — Elige tus Modalidades",
        description=(
            "\u200b\n"
            "Selecciona los botones de las modalidades en las que quieres ser testeado.\n"
            "Cada vez que un Tester abra la waitlist de esa modalidad, **recibirás un ping al instante** para que no te quedes sin cupo.\n\n"
            "• Pulsa una modalidad para **activar o desactivar** su rol de ping.\n"
            "• Usa **Activar Todos** si quieres recibir avisos de cualquier modalidad.\n"
            "• Usa **Quitar Todos** para silenciar todas las notificaciones."
        ),
        color=COLOR_BLURPLE,
    )


def embed_panel_ht3() -> discord.Embed:
    return discord.Embed(
        title="👑 Solicitud de Test — HT3 o Superior",
        description=(
            "\u200b\n"
            "Canal exclusivo para jugadores que ya cuentan con **cualquier rol LT3 o superior** "
            "(`LT3`, `MT3`, `HT3`, `LT2`, `MT2`, `HT2`, `LT1`, `MT1` o `HT1`) en alguna modalidad.\n\n"
            "• **Requisitos:** tener al menos un rol **LT3+** y cuenta verificada en `#registro`.\n"
            "• **Proceso:** pulsa el botón y selecciona en el menú la modalidad donde tienes **LT3+** para abrir tu sala privada.\n"
            "⚠️ **ADVERTENCIA (1 SOLA MODALIDAD):** solo puedes escoger un **High Test HT3+** de **una sola modalidad**. "
            "Al abrirse tu sala se activará un **cooldown de 1 semana** y **NO podrás pedir test HT3+ de ninguna otra modalidad** hasta cumplirlo.\n"
            "• **Publicación:** al finalizar el test, el resultado se publica automáticamente en **High Results** y se refleja en la web."
        ),
        color=discord.Color.gold(),
    )


def embed_waitlist_cerrada(modo_display: str, rol_tester: discord.Role | None, limite: int = LIMITE_COLA_DEFAULT) -> discord.Embed:
    mencion = rol_tester.mention if rol_tester else "`Sin rol asignado`"
    return discord.Embed(
        title=f"📝 Evaluation Waitlist — {modo_display}",
        description=(
            "\u200b\nLa cola de evaluación se encuentra **cerrada** en este momento.\n"
            "Espera a que un tester disponible abra la waitlist para poder unirte.\n\n"
            f"• **Testers:** {mencion}\n\n• **Capacidad máxima:** `{limite}`\n\n• **Estado:** Cerrada\n\n"
            "🛑 **Debes tener tu cuenta verificada en el canal de registro para participar.**"
        ),
        color=COLOR_CARMESI,
    )


def embed_waitlist_abierta(
    modo_display: str, rol_tester: discord.Role | None, cola: list[int], limite: int = LIMITE_COLA_DEFAULT
) -> discord.Embed:
    mencion = rol_tester.mention if rol_tester else "`Sin rol asignado`"
    lista = "\n".join(f"`{i + 1}.` <@{uid}>" for i, uid in enumerate(cola)) if cola else "*Cola vacía — pulsa **Unirse a la Waitlist** para entrar.*"
    return discord.Embed(
        title=f"📝 Evaluation Waitlist — {modo_display}",
        description=(
            "\u200b\nLa cola de evaluación está **abierta**.\n"
            "Al unirte, serás llamado a un canal privado 1 a 1 cuando sea tu turno.\n\n"
            f"• **Testers:** {mencion}\n\n• **En cola:** `{len(cola)}/{limite}`\n\n{lista}"
        ),
        color=COLOR_ACTIVO,
    )


def embed_panel_testers(modo_display: str, cola: list[int], limite: int = LIMITE_COLA_DEFAULT) -> discord.Embed:
    lista = "\n".join(f"`{i + 1}.` <@{uid}>" for i, uid in enumerate(cola)) if cola else "*No hay jugadores esperando en la cola.*"
    return discord.Embed(
        title=f"⚔️ Panel de Testers — {modo_display}",
        description=(
            "\u200b\nPulsa **Atender Siguiente** para abrir un canal privado 1 a 1 con el próximo jugador.\n\n"
            f"• **En espera:** `{len(cola)}/{limite}`\n\n{lista}"
        ),
        color=COLOR_BLURPLE,
    )


async def actualizar_paneles_cola(guild: discord.Guild, waitlist_channel: discord.TextChannel):
    _, modo_display = detectar_modalidad(waitlist_channel.name)
    modo_display = modo_display or waitlist_channel.name
    rol_tester = obtener_rol_tester(guild, waitlist_channel)
    limite = obtener_limite_cola(waitlist_channel.id)
    estado = waitlists_abiertas.get(waitlist_channel.id)

    async for msg in waitlist_channel.history(limit=10):
        if msg.author == bot.user and msg.embeds:
            embed = (
                embed_waitlist_abierta(modo_display, rol_tester, estado["queue"], limite)
                if estado is not None
                else embed_waitlist_cerrada(modo_display, rol_tester, limite)
            )
            await msg.edit(embed=embed, view=WaitlistView())
            break

    if estado and estado.get("tester_channel_id"):
        ch_tester = guild.get_channel(estado["tester_channel_id"])
        if ch_tester:
            async for msg in ch_tester.history(limit=10):
                if msg.author == bot.user and msg.embeds:
                    await msg.edit(embed=embed_panel_testers(modo_display, estado["queue"], limite), view=TesterQueueView())
                    break


def obtener_datos_test(channel: discord.TextChannel):
    if channel.id in tests_activos:
        return tests_activos[channel.id]
    t = parsear_topic(channel.topic)
    if "uid" in t and "tid" in t and "mode" in t:
        info = {"user_id": int(t["uid"]), "tester_id": int(t["tid"]), "mode": t["mode"], "nick": t.get("nick", ""), "region": t.get("region", "")}
        tests_activos[channel.id] = info
        return info
    return None


def tester_tiene_test_activo(guild: discord.Guild, tester_id: int) -> discord.TextChannel | None:
    for cid, info in list(tests_activos.items()):
        ch = guild.get_channel(cid)
        if not ch:
            tests_activos.pop(cid, None)
            continue
        if info["tester_id"] == tester_id:
            return ch
    return next((ch for ch in guild.text_channels if ch.name.startswith("test-") and parsear_topic(ch.topic).get("tid") == str(tester_id)), None)


def jugador_tiene_test_activo(guild: discord.Guild, user_id: int) -> discord.TextChannel | None:
    for cid, info in list(tests_activos.items()):
        ch = guild.get_channel(cid)
        if not ch:
            tests_activos.pop(cid, None)
            continue
        if info["user_id"] == user_id:
            return ch
    return next((ch for ch in guild.text_channels if ch.name.startswith("test-") and parsear_topic(ch.topic).get("uid") == str(user_id)), None)


# ==========================================
# MODALES Y SELECTORES (REGISTRO, WAITLIST Y HT3+)
# ==========================================
class RegistroModal(discord.ui.Modal, title="Verificar Cuenta"):
    nick_input = discord.ui.TextInput(
        label="Username exacto de Minecraft (sin espacios)",
        placeholder="Ej: Notch", min_length=2, max_length=20, required=True,
    )
    region_input = discord.ui.TextInput(
        label="Región (SOLO UNA: SA, NA, EU, AS, OC)",
        placeholder="Ej: NA", min_length=2, max_length=2, required=True,
    )

    async def on_submit(self, interaction: discord.Interaction):
        nick = self.nick_input.value.strip()
        region = self.region_input.value.strip().upper()
        if " " in nick:
            return await interaction.response.send_message(
                "❌ El username de Minecraft no puede llevar espacios.", ephemeral=True
            )
        if region not in REGIONES_VALIDAS:
            return await interaction.response.send_message(
                "❌ Región inválida. Escribe **solo una** de estas: `SA`, `NA`, `EU`, `AS` u `OC` (sin barras ni espacios).",
                ephemeral=True,
            )
        await interaction.response.defer(ephemeral=True)
        ok, mensaje, es_premium, nick_final, mc_uuid = await registrar_o_actualizar_perfil(
            interaction.user.id, nick, region
        )
        if ok:
            avatar_ref = mc_uuid if (es_premium and mc_uuid) else nick_final
            embed = discord.Embed(title="Cuenta Verificada", description=f"\u200b\n{mensaje}", color=COLOR_ACTIVO)
            embed.set_thumbnail(url=f"https://mc-heads.net/avatar/{quote(avatar_ref, safe='')}/128")
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.followup.send(mensaje, ephemeral=True)


class ConfirmarTierModal(discord.ui.Modal, title="Confirmar Tier"):
    prev_input = discord.ui.TextInput(
        label="Previous Rank (opcional, vacío = automático)",
        placeholder="Déjalo vacío para leerlo de la web", required=False, max_length=10,
    )

    def __init__(self, user_id: int, tester_id: int, gamemode_id: str, nick: str, region: str, tier_nuevo: str):
        super().__init__(title=f"Entregar Tier — {tier_nuevo}")
        self.user_id, self.tester_id, self.gamemode_id = user_id, tester_id, gamemode_id
        self.nick, self.region, self.tier_nuevo = nick, region, tier_nuevo

    async def on_submit(self, interaction: discord.Interaction):
        tier_nuevo = self.tier_nuevo
        tier_ant_manual = self.prev_input.value.strip().upper()

        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        gamemode_id = self.gamemode_id
        nombre_modo = MODOS_SUPABASE.get(gamemode_id, gamemode_id)

        perfil = await obtener_registro_supabase(self.user_id, refrescar_mojang=True)
        nick = perfil["username"] if perfil else self.nick
        region = normalizar_region(perfil["region"] if perfil else self.region)
        mc_uuid = perfil.get("mc_uuid") if perfil else None
        is_premium = bool(perfil.get("is_premium")) if perfil else False

        if not nick or not region:
            ch_reg = buscar_canal_por_nombre(guild, "registro")
            return await interaction.followup.send(
                f"⚠️ <@{self.user_id}> no tiene su cuenta verificada. Pídele que se registre en {ch_reg.mention if ch_reg else '`#registro`'}.",
                ephemeral=True,
            )

        prev_rank_legible = (
            formatear_nombre_tier(tier_ant_manual)
            if tier_ant_manual
            else formatear_nombre_tier(
                await obtener_tier_previo_supabase(self.user_id, nick, gamemode_id, mc_uuid=mc_uuid)
            )
        )
        rank_earned_legible = formatear_nombre_tier(tier_nuevo)
        web_ok, msg_web = await guardar_tier_supabase(
            user_id=self.user_id, nick=nick, region=region, gamemode_id=gamemode_id,
            tier_code=tier_nuevo, mc_uuid=mc_uuid, is_premium=is_premium,
        )

        canal_res = buscar_canal_por_nombre(guild, "results", excluir="high")
        if not canal_res:
            msg_discord = "⚠️ No encontré el canal `#results` en el servidor."
        else:
            avatar_ref = mc_uuid if (is_premium and mc_uuid) else nick
            embed_res = discord.Embed(title=f"{nick}'s Test Results 🏆", color=COLOR_BLURPLE, timestamp=datetime.now(timezone.utc))
            embed_res.set_thumbnail(url=f"https://mc-heads.net/avatar/{quote(avatar_ref, safe='')}/128")
            embed_res.add_field(name="Tester:", value=f"<@{self.tester_id}>", inline=False)
            embed_res.add_field(name="Region:", value=region, inline=False)
            embed_res.add_field(name="Username:", value=nick, inline=False)
            embed_res.add_field(name="Gamemode:", value=nombre_modo, inline=False)
            embed_res.add_field(name="Previous Rank:", value=prev_rank_legible, inline=False)
            embed_res.add_field(name="Rank Earned:", value=rank_earned_legible, inline=False)
            try:
                msg_pub = await canal_res.send(content=f"<@{self.user_id}>", embed=embed_res)
                for emoji in REACCIONES_RESULTADO:
                    try:
                        await msg_pub.add_reaction(emoji)
                    except Exception:
                        pass
                msg_discord = f"✅ Resultado publicado en {canal_res.mention}."
            except discord.Forbidden:
                msg_discord = f"⚠️ Sin permisos para enviar mensajes en {canal_res.mention}."
            except Exception as e:
                msg_discord = f"⚠️ Error publicando en {canal_res.mention}: `{e}`"

        msg_rol = await actualizar_rol_tier_modalidad(guild, guild.get_member(self.user_id), gamemode_id, tier_nuevo)
        await aplicar_cooldown(guild, self.user_id, gamemode_id, COOLDOWN_NORMAL_HORAS)
        await enviar_log(
            guild, f"🏆 Test Finalizado — {nombre_modo}",
            f"**Jugador:** <@{self.user_id}> (`{nick}` | `{region}`)\n**Tester:** <@{self.tester_id}>\n"
            f"**Previous Rank:** {prev_rank_legible}\n**Rank Earned:** **{rank_earned_legible}** (`{tier_nuevo}`)\n"
            f"**Web:** {'Actualizada' if web_ok else 'Con advertencia'}",
            color=COLOR_ACTIVO,
        )

        await interaction.followup.send("\n".join(x for x in (msg_discord, msg_web, msg_rol) if x), ephemeral=True)
        canal_test = interaction.channel
        tests_activos.pop(canal_test.id, None)
        try:
            await canal_test.send(f"✅ Test completado para <@{self.user_id}> (**{tier_nuevo}** en **{nombre_modo}**). Este canal se cerrará en 10 segundos.")
            await asyncio.sleep(10)
            await canal_test.delete(reason="Test finalizado")
        except Exception:
            pass


class SeleccionTierWaitlistSelect(discord.ui.Select):
    def __init__(self, info: dict):
        self.info = info
        options = [discord.SelectOption(label=tier, value=tier, description=formatear_nombre_tier(tier)) for tier in TIERS_WAITLIST_SELECT]
        super().__init__(placeholder="Elige el tier (LT5 hasta MT3)...", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(
            ConfirmarTierModal(
                user_id=self.info["user_id"], tester_id=interaction.user.id, gamemode_id=self.info["mode"],
                nick=self.info.get("nick", ""), region=self.info.get("region", ""), tier_nuevo=self.values[0],
            )
        )


class SeleccionTierWaitlistView(discord.ui.View):
    def __init__(self, info: dict):
        super().__init__(timeout=120)
        self.add_item(SeleccionTierWaitlistSelect(info))


class EntregarTierHT3Modal(discord.ui.Modal, title="Entregar Tier — High Test HT3+"):
    tier_input = discord.ui.TextInput(
        label="Tier asignado (solo LT3 hasta HT1)",
        placeholder="Ej: LT3, MT3, HT3, LT2, MT2, HT2, LT1, MT1, HT1",
        min_length=3, max_length=4, required=True,
    )
    resultado_input = discord.ui.TextInput(
        label="Resultado del test (PASSED/FAILED + Tier)",
        placeholder="Ej: PASSED HT3  o  FAILED LT2",
        min_length=5, max_length=30, required=True,
    )
    combates_input = discord.ui.TextInput(
        label="Combates y marcadores (vs. testers)",
        style=discord.TextStyle.paragraph,
        placeholder="HT3 Fights\nWon 10-7 vs. Seismical\nWon 10-1 vs. Rcbbe\n\nLT2 Fight:\nLost 4-10 vs. Cranebane",
        min_length=5, max_length=1000, required=True,
    )

    def __init__(self, user_id: int, tester_id: int, gamemode_id: str):
        super().__init__()
        self.user_id, self.tester_id, self.gamemode_id = user_id, tester_id, gamemode_id

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return await interaction.response.send_message("❌ Error de servidor.", ephemeral=True)

        if interaction.user.id == self.user_id:
            return await interaction.response.send_message(
                "❌ No puedes entregarte un tier a ti mismo en tu propio High Test HT3+. Debe evaluarte otro Tester.",
                ephemeral=True,
            )

        roles_tester = obtener_roles_tester_modalidad(guild, self.gamemode_id)
        if not es_staff(interaction.user) and not any(r in interaction.user.roles for r in roles_tester):
            return await interaction.response.send_message(
                "❌ Solo un Tester de esta modalidad o Staff puede entregar este tier.", ephemeral=True
            )

        tier_nuevo = self.tier_input.value.strip().upper()
        if tier_nuevo not in TIERS_REQUISITO_HT3:
            return await interaction.response.send_message(
                f"❌ En High Test solo se asignan tiers de **LT3 para arriba** (`LT3`, `MT3`, `HT3`, `LT2`, `MT2`, `HT2`, `LT1`, `MT1`, `HT1`). Recibido: `{tier_nuevo}`.",
                ephemeral=True,
            )

        await interaction.response.defer(ephemeral=True)
        gamemode_id = self.gamemode_id
        nombre_modo = MODOS_SUPABASE.get(gamemode_id, gamemode_id)

        perfil = await obtener_registro_supabase(self.user_id, refrescar_mojang=True)
        if not perfil:
            ch_reg = buscar_canal_por_nombre(guild, "registro")
            return await interaction.followup.send(
                f"⚠️ <@{self.user_id}> no tiene su cuenta verificada. Pídele que se registre primero en {ch_reg.mention if ch_reg else '`#registro`'}.",
                ephemeral=True,
            )

        nick, region = perfil["username"], normalizar_region(perfil["region"])
        mc_uuid, is_premium = perfil.get("mc_uuid"), bool(perfil.get("is_premium"))

        web_ok, msg_web = await guardar_tier_supabase(
            user_id=self.user_id, nick=nick, region=region, gamemode_id=gamemode_id,
            tier_code=tier_nuevo, mc_uuid=mc_uuid, is_premium=is_premium,
        )

        res_raw = self.resultado_input.value.strip().upper()
        partes_res = res_raw.split()
        if len(partes_res) >= 2 and partes_res[0] in ("PASSED", "FAILED"):
            estado_verbo, tier_objetivo = partes_res[0], partes_res[1]
        elif res_raw in ("PASSED", "FAILED"):
            estado_verbo, tier_objetivo = res_raw, tier_nuevo
        else:
            estado_verbo, tier_objetivo = "PASSED", tier_nuevo

        bloque_combates = formatear_combates_ht3(self.combates_input.value)
        rol_high = buscar_rol_high_results(guild)
        linea_ping = f"\n{rol_high.mention}" if rol_high else ""

        mensaje_high = (
            f"<@{self.user_id}> - **{nick}** - has **{estado_verbo}** their **{tier_objetivo}** Test ({nombre_modo})\n\n"
            f"{bloque_combates}{linea_ping}"
        )

        canal_high = buscar_canal_high_results(guild)
        if not canal_high:
            msg_discord = "⚠️ No encontré un canal `#high-results` en el servidor."
        else:
            try:
                msg_pub = await canal_high.send(
                    content=mensaje_high, allowed_mentions=discord.AllowedMentions(users=True, roles=True),
                )
                for emoji in REACCIONES_RESULTADO:
                    try:
                        await msg_pub.add_reaction(emoji)
                    except Exception:
                        pass
                msg_discord = f"✅ Resultado publicado en {canal_high.mention}."
            except discord.Forbidden:
                msg_discord = f"⚠️ Sin permisos para enviar mensajes en {canal_high.mention}."
            except Exception as e:
                msg_discord = f"⚠️ Error publicando en {canal_high.mention}: `{e}`"

        msg_rol = await actualizar_rol_tier_modalidad(guild, guild.get_member(self.user_id), gamemode_id, tier_nuevo)
        fin = await aplicar_cooldown(guild, self.user_id, "ht3", COOLDOWN_HT3_HORAS)
        ts = int(fin.timestamp())

        await enviar_log(
            guild, f"👑 High Test HT3+ Finalizado — {nombre_modo}",
            f"**Jugador:** <@{self.user_id}> (`{nick}` | `{region}`)\n**Tester:** <@{self.tester_id}>\n"
            f"**Resultado:** **{estado_verbo} {tier_objetivo}** (Tier asignado: `{tier_nuevo}`)\n"
            f"**Web:** {'Actualizada' if web_ok else 'Con advertencia'}\n**Cooldown HT3+:** 1 semana (termina <t:{ts}:f>)",
            color=discord.Color.gold(),
        )

        await interaction.followup.send("\n".join(x for x in (msg_discord, msg_web, msg_rol) if x), ephemeral=True)
        canal_ht3 = interaction.channel
        try:
            await canal_ht3.send(
                f"👑 High Test completado para <@{self.user_id}> (**{tier_nuevo}** en **{nombre_modo}**). "
                f"Cooldown HT3+ activo hasta <t:{ts}:f>. Este canal se cerrará en 10 segundos."
            )
            await asyncio.sleep(10)
            await canal_ht3.delete(reason="High Test HT3+ finalizado")
        except Exception:
            pass


# ==========================================
# VISTAS PERSISTENTES (REGISTRO, PINGS, WAITLIST, HT3+)
# ==========================================
class RegistroView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Verificar Cuenta", style=discord.ButtonStyle.primary, custom_id="reg_abrir_modal")
    async def abrir_registro(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(RegistroModal())

    @discord.ui.button(label="Ver Perfil", style=discord.ButtonStyle.primary, custom_id="reg_ver_perfil")
    async def ver_perfil(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        perfil = await obtener_registro_supabase(interaction.user.id, refrescar_mojang=True)
        if not perfil:
            return await interaction.followup.send("ℹ️ Todavía no has verificado tu cuenta. Pulsa **Verificar Cuenta** para empezar.", ephemeral=True)
        nick, region, es_prem = perfil["username"], perfil["region"], bool(perfil.get("is_premium"))
        tipo = "Premium *(permanente • Auto-Sync activo)*" if es_prem else "No-Premium *(permanente)*"
        avatar_ref = perfil["mc_uuid"] if (es_prem and perfil.get("mc_uuid")) else nick
        embed = discord.Embed(
            title="Perfil de Evaluación",
            description=f"\u200b\n• **Username:** `{nick}`\n• **Región:** `{region}`\n• **Cuenta:** {tipo}",
            color=COLOR_BLURPLE,
        )
        embed.set_thumbnail(url=f"https://mc-heads.net/avatar/{quote(avatar_ref, safe='')}/128")
        await interaction.followup.send(embed=embed, ephemeral=True)


class BotonPingModalidad(discord.ui.Button):
    def __init__(self, modo_id: str, modo_display: str, emoji: str, row: int):
        super().__init__(
            label=modo_display,
            emoji=emoji,
            style=discord.ButtonStyle.primary,
            custom_id=f"ping_toggle_{modo_id}",
            row=row,
        )
        self.modo_id = modo_id
        self.modo_display = modo_display

    async def callback(self, interaction: discord.Interaction):
        guild = interaction.guild
        miembro = interaction.user
        if not guild or not isinstance(miembro, discord.Member):
            return await interaction.response.send_message("❌ Error de servidor.", ephemeral=True)

        rol = buscar_rol_ping_modalidad(guild, self.modo_id)
        if not rol:
            return await interaction.response.send_message(
                f"⚠️ Todavía no existe un rol de ping para **{self.modo_display}** (`Ping {self.modo_display}`). Pide al Staff que ejecute `!panelpings`.",
                ephemeral=True,
            )

        try:
            if rol in miembro.roles:
                await miembro.remove_roles(rol, reason=f"Desactivó ping de {self.modo_display}")
                await interaction.response.send_message(
                    f"🔕 Desactivaste las notificaciones de **{self.modo_display}** ({rol.mention}).",
                    ephemeral=True,
                )
            else:
                await miembro.add_roles(rol, reason=f"Activó ping de {self.modo_display}")
                await interaction.response.send_message(
                    f"🔔 Activaste las notificaciones de **{self.modo_display}** ({rol.mention}). Te avisaremos apenas abra su waitlist.",
                    ephemeral=True,
                )
        except discord.Forbidden:
            await interaction.response.send_message(
                f"⚠️ No tengo permisos para gestionar {rol.mention}. Pide al Staff que suba el rol del bot por encima de los roles de Ping.",
                ephemeral=True,
            )
        except Exception as e:
            await interaction.response.send_message(f"⚠️ Error actualizando rol: `{e}`", ephemeral=True)


class PingRolesView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        for modo_id, modo_display, emoji, fila in MODOS_PING_PANEL:
            self.add_item(BotonPingModalidad(modo_id, modo_display, emoji, fila))

    @discord.ui.button(label="Activar Todos", emoji="🔔", style=discord.ButtonStyle.success, custom_id="ping_todos_on", row=2)
    async def activar_todos(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild, miembro = interaction.guild, interaction.user
        if not guild or not isinstance(miembro, discord.Member):
            return await interaction.response.send_message("❌ Error de servidor.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        roles_modo = [r for m_id, _, _, _ in MODOS_PING_PANEL if (r := buscar_rol_ping_modalidad(guild, m_id))]
        faltantes = [r for r in roles_modo if r not in miembro.roles]
        if not faltantes:
            return await interaction.followup.send("✅ Ya tienes activos todos los roles de ping disponibles.", ephemeral=True)
        try:
            await miembro.add_roles(*faltantes, reason="Activó todos los pings de waitlist")
            await interaction.followup.send(
                f"🔔 Se activaron **{len(faltantes)}** notificaciones: {', '.join(r.mention for r in faltantes)}.",
                ephemeral=True,
            )
        except discord.Forbidden:
            await interaction.followup.send("⚠️ No tengo permisos suficientes para asignar los roles de Ping (revisa la jerarquía del bot).", ephemeral=True)

    @discord.ui.button(label="Quitar Todos", emoji="🔕", style=discord.ButtonStyle.danger, custom_id="ping_todos_off", row=2)
    async def quitar_todos(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild, miembro = interaction.guild, interaction.user
        if not guild or not isinstance(miembro, discord.Member):
            return await interaction.response.send_message("❌ Error de servidor.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        roles_modo = [r for m_id, _, _, _ in MODOS_PING_PANEL if (r := buscar_rol_ping_modalidad(guild, m_id))]
        actuales = [r for r in roles_modo if r in miembro.roles]
        if not actuales:
            return await interaction.followup.send("ℹ️ No tienes ningún rol de ping activo.", ephemeral=True)
        try:
            await miembro.remove_roles(*actuales, reason="Desactivó todos los pings de waitlist")
            await interaction.followup.send(f"🔕 Se desactivaron **{len(actuales)}** notificaciones de waitlist.", ephemeral=True)
        except discord.Forbidden:
            await interaction.followup.send("⚠️ No tengo permisos suficientes para quitar los roles de Ping (revisa la jerarquía del bot).", ephemeral=True)

    @discord.ui.button(label="Mis Pings", emoji="📋", style=discord.ButtonStyle.secondary, custom_id="ping_ver_mios", row=2)
    async def ver_mios(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild, miembro = interaction.guild, interaction.user
        if not guild or not isinstance(miembro, discord.Member):
            return await interaction.response.send_message("❌ Error de servidor.", ephemeral=True)
        activos = [
            f"• **{disp}:** {rol.mention}"
            for m_id, disp, _, _ in MODOS_PING_PANEL
            if (rol := buscar_rol_ping_modalidad(guild, m_id)) and rol in miembro.roles
        ]
        if not activos:
            return await interaction.response.send_message(
                "ℹ️ Todavía no tienes ninguna notificación de waitlist activa. Pulsa cualquier modalidad arriba para activarla.",
                ephemeral=True,
            )
        await interaction.response.send_message(
            f"🔔 **Tus notificaciones activas ({len(activos)}):**\n" + "\n".join(activos),
            ephemeral=True,
        )


class HT3ChannelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Entregar Tier", style=discord.ButtonStyle.success, custom_id="ht3_entregar")
    async def entregar_tier(self, interaction: discord.Interaction, button: discord.ui.Button):
        topic = parsear_topic(interaction.channel.topic)
        if "uid" not in topic or not topic["uid"].isdigit():
            return await interaction.response.send_message("❌ No encontré los datos de este ticket HT3+.", ephemeral=True)

        user_id, slug_modo = int(topic["uid"]), topic.get("mode", "")
        if interaction.user.id == user_id:
            return await interaction.response.send_message(
                "❌ No puedes evaluarte ni subirte el tier en tu propio ticket HT3+. Debe atenderte otro Tester.",
                ephemeral=True,
            )

        roles_tester = obtener_roles_tester_modalidad(interaction.guild, slug_modo)
        if not es_staff(interaction.user) and not any(r in interaction.user.roles for r in roles_tester):
            return await interaction.response.send_message("❌ Solo un Tester de esta modalidad o Staff puede entregar el tier.", ephemeral=True)
        if slug_modo not in MODOS_SUPABASE:
            return await interaction.response.send_message("⚠️ No se detectó una modalidad válida para sincronizar con la web. Usa `!settier`.", ephemeral=True)

        await interaction.response.send_modal(EntregarTierHT3Modal(user_id=user_id, tester_id=interaction.user.id, gamemode_id=slug_modo))

    @discord.ui.button(label="Cerrar (CD 7d)", style=discord.ButtonStyle.secondary, custom_id="ht3_finalizar")
    async def finalizar(self, interaction: discord.Interaction, button: discord.ui.Button):
        topic = parsear_topic(interaction.channel.topic)
        if "uid" not in topic or not topic["uid"].isdigit():
            return await interaction.response.send_message("❌ No encontré los datos de este ticket HT3+.", ephemeral=True)

        user_id, slug_modo = int(topic["uid"]), topic.get("mode", "ht3")
        if interaction.user.id == user_id:
            return await interaction.response.send_message(
                "❌ No puedes cerrar tu propio ticket HT3+. Debe cerrarlo otro Tester.",
                ephemeral=True,
            )

        nombre_modo = MODOS_SUPABASE.get(slug_modo, slug_modo.upper())
        roles_tester = obtener_roles_tester_modalidad(interaction.guild, slug_modo)
        if not es_staff(interaction.user) and not any(r in interaction.user.roles for r in roles_tester):
            return await interaction.response.send_message("❌ Solo un Tester de esta modalidad o Staff puede cerrar este ticket.", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        fin = await aplicar_cooldown(interaction.guild, user_id, "ht3", COOLDOWN_HT3_HORAS)
        ts = int(fin.timestamp())
        await enviar_log(
            interaction.guild, f"👑 Sala HT3+ Cerrada sin Resultado — {nombre_modo}",
            f"**Jugador:** <@{user_id}>\n**Cerrado por:** {interaction.user.mention}\n**Cooldown HT3+:** 1 semana (termina <t:{ts}:f>)",
            color=discord.Color.orange(),
        )
        await interaction.followup.send(f"✅ Cooldown de **7 días** confirmado para <@{user_id}>. Cerrando canal...", ephemeral=True)
        try:
            await interaction.channel.send(
                f"👑 Sala HT3+ cerrada por {interaction.user.mention}. <@{user_id}> podrá volver a solicitar un test HT3+ <t:{ts}:R>. Cerrando en 5 segundos..."
            )
            await asyncio.sleep(5)
            await interaction.channel.delete(reason="Sala HT3+ cerrada con CD 7d")
        except Exception:
            pass

    @discord.ui.button(label="Cancelar (Sin CD)", style=discord.ButtonStyle.danger, custom_id="ht3_cancelar")
    async def cancelar(self, interaction: discord.Interaction, button: discord.ui.Button):
        topic = parsear_topic(interaction.channel.topic)
        slug_modo = topic.get("mode", "ht3")
        user_id = int(topic["uid"]) if topic.get("uid", "").isdigit() else None
        if user_id and interaction.user.id == user_id:
            return await interaction.response.send_message(
                "❌ No puedes cancelar tu propio ticket HT3+ ni borrarte el cooldown. Debe hacerlo otro Tester.",
                ephemeral=True,
            )

        roles_tester = obtener_roles_tester_modalidad(interaction.guild, slug_modo)
        if not es_staff(interaction.user) and not any(r in interaction.user.roles for r in roles_tester):
            return await interaction.response.send_message("❌ Solo un Tester de esta modalidad o Staff puede cancelar este ticket.", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        if user_id and db_data["cooldowns"].pop(f"{user_id}:ht3", None) is not None:
            await guardar_db(interaction.guild)
        await interaction.followup.send("Cancelando solicitud HT3+ y liberando cooldown...", ephemeral=True)
        try:
            await interaction.channel.send("❌ Solicitud HT3+ cancelada (cooldown liberado). Cerrando en 5 segundos...")
            await asyncio.sleep(5)
            await interaction.channel.delete(reason="Solicitud HT3+ cancelada")
        except Exception:
            pass


class SeleccionModalidadHT3Select(discord.ui.Select):
    def __init__(self, opciones_ht3: list[tuple[str, str, str]], categoria_id: int | None):
        self.categoria_id = categoria_id
        options = [
            discord.SelectOption(label=gm_display[:100], value=gm_id[:100], description=f"Rol detectado: {rol_nombre}"[:100])
            for gm_id, gm_display, rol_nombre in opciones_ht3[:25]
        ]
        super().__init__(placeholder="Elige la modalidad LT3+ a testear...", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return await interaction.response.send_message("❌ Error de servidor.", ephemeral=True)

        user_id = interaction.user.id
        if user_id in ht3_creando:
            return await interaction.response.edit_message(content="⏳ Ya se está creando tu sala HT3+. Espera un momento.", view=None)

        fin_cd = obtener_cooldown(user_id, "ht3")
        if fin_cd:
            ts = int(fin_cd.timestamp())
            return await interaction.response.edit_message(
                content=f"⏳ Ya solicitaste un High Test **HT3+** recientemente.\nSolo puedes elegir **una sola modalidad** por semana; podrás volver a solicitar otro <t:{ts}:R> (<t:{ts}:f>).",
                view=None,
            )

        canal_abierto = usuario_tiene_ht3_abierto(guild, user_id)
        if canal_abierto:
            return await interaction.response.edit_message(content=f"⚠️ Ya tienes una sala **HT3+** abierta en {canal_abierto.mention}.", view=None)

        miembro = guild.get_member(user_id)
        opciones_actuales = obtener_modalidades_ht3_plus(guild, miembro or interaction.user)
        validos_map = {gm_id: (gm_disp, r_nom) for gm_id, gm_disp, r_nom in opciones_actuales}

        elegido_id = self.values[0]
        if elegido_id not in validos_map:
            return await interaction.response.edit_message(content="❌ Ya no cumples con el requisito de **LT3+** en esa modalidad.", view=None)

        ht3_creando.add(user_id)
        try:
            await interaction.response.edit_message(content="⏳ Creando tu sala privada para la evaluación...", view=None)

            gm_display, rol_nombre = validos_map[elegido_id]
            slug_modo = elegido_id if elegido_id in MODOS_SUPABASE else "ht3"
            perfil = await obtener_registro_supabase(user_id, refrescar_mojang=True)
            nick = perfil["username"] if perfil else interaction.user.display_name
            region = perfil["region"] if perfil else "N/A"
            es_prem = bool(perfil.get("is_premium")) if perfil else False
            avatar_ref = (perfil["mc_uuid"] if (es_prem and perfil.get("mc_uuid")) else nick) if perfil else ""

            roles_tester_modo = obtener_roles_tester_modalidad(guild, slug_modo)
            roles_supervision = obtener_roles_supervision_ht3(guild)
            overwrites = {
                guild.default_role: discord.PermissionOverwrite(view_channel=False),
                guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True, embed_links=True, read_message_history=True),
                interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
            }
            for rol in list({r.id: r for r in (roles_supervision + roles_tester_modo)}.values()):
                overwrites[rol] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)

            categoria = guild.get_channel(self.categoria_id) if self.categoria_id else interaction.channel.category
            nombre_limpio = "".join(c for c in interaction.user.name.lower() if c.isalnum())[:12] or "player"

            try:
                canal_ht3 = await guild.create_text_channel(
                    name=f"ht3-{slug_modo}-{nombre_limpio}",
                    category=categoria, overwrites=overwrites,
                    topic=construir_topic({"uid": user_id, "mode": slug_modo}),
                    reason=f"Solicitud HT3+ ({gm_display}) de {interaction.user}",
                )
            except discord.Forbidden:
                return await interaction.edit_original_response(content="❌ No tengo permiso de **Gestionar canales** para crear la sala HT3+.")

            fin_cd_nuevo = await aplicar_cooldown(guild, user_id, "ht3", COOLDOWN_HT3_HORAS)
            ts_nuevo = int(fin_cd_nuevo.timestamp())

            menciones_testers = " ".join(r.mention for r in roles_tester_modo)
            testers_txt = ", ".join(f"`{r.name}`" for r in roles_tester_modo) if roles_tester_modo else "`Sin rol detectado`"
            embed_ticket = discord.Embed(
                title=f"👑 Solicitud HT3+ — {gm_display}",
                description=(
                    "\u200b\n"
                    f"• **Jugador:** {interaction.user.mention}\n"
                    f"• **Nick / Región:** `{nick}` (`{region}`)\n"
                    f"• **Modalidad elegida:** **{gm_display}**\n"
                    f"• **Rol LT3+:** `{rol_nombre}`\n"
                    f"• **Testers habilitados:** {testers_txt}\n"
                    f"• **Cooldown HT3+ (1 semana):** activo hasta <t:{ts_nuevo}:f>\n\n"
                    "Cuando finalice el combate, usa **Entregar Tier** para publicar en `#high-results` y actualizar la web."
                ),
                color=discord.Color.gold(),
            )
            if avatar_ref:
                embed_ticket.set_thumbnail(url=f"https://mc-heads.net/avatar/{quote(avatar_ref, safe='')}/128")

            await canal_ht3.send(
                content=f"{interaction.user.mention} {menciones_testers}".strip(),
                embed=embed_ticket, view=HT3ChannelView(),
                allowed_mentions=discord.AllowedMentions(users=True, roles=True),
            )
            await enviar_log(
                guild, "👑 Nueva Solicitud HT3+",
                f"**Jugador:** {interaction.user.mention} (`{nick}`)\n**Modalidad:** {gm_display} (`{rol_nombre}`)\n"
                f"**Sala:** {canal_ht3.mention}\n**Cooldown HT3+:** termina <t:{ts_nuevo}:R>",
                color=discord.Color.gold(),
            )
            await interaction.edit_original_response(
                content=(
                    f"✅ Solicitud enviada para **{gm_display}**. Se abrió tu sala en {canal_ht3.mention}.\n"
                    f"⚠️ Se activó tu **cooldown de 1 semana** (<t:{ts_nuevo}:R>): no podrás solicitar otro test HT3+ de ninguna otra modalidad hasta entonces."
                )
            )
        finally:
            ht3_creando.discard(user_id)


class SeleccionModalidadHT3View(discord.ui.View):
    def __init__(self, opciones_ht3: list[tuple[str, str, str]], categoria_id: int | None):
        super().__init__(timeout=120)
        self.add_item(SeleccionModalidadHT3Select(opciones_ht3, categoria_id))


class SolicitudHT3View(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Solicitar Test HT3+", style=discord.ButtonStyle.primary, custom_id="ht3_solicitar")
    async def solicitar(self, interaction: discord.Interaction, button: discord.ui.Button):
        user_id, guild = interaction.user.id, interaction.guild
        if user_id in ht3_creando:
            return await interaction.response.send_message("⏳ Ya se está procesando tu solicitud HT3+.", ephemeral=True)

        fin_cd = obtener_cooldown(user_id, "ht3")
        if fin_cd:
            ts = int(fin_cd.timestamp())
            return await interaction.response.send_message(
                f"⏳ Ya solicitaste un High Test **HT3+** recientemente.\nSolo puedes hacer el test de **una sola modalidad** por semana; podrás volver a solicitar otro <t:{ts}:R> (<t:{ts}:f>).",
                ephemeral=True,
            )

        canal_abierto = usuario_tiene_ht3_abierto(guild, user_id)
        if canal_abierto:
            return await interaction.response.send_message(f"⚠️ Ya tienes una sala **HT3+** abierta en {canal_abierto.mention}.", ephemeral=True)

        miembro = guild.get_member(user_id) if guild else None
        opciones_ht3 = obtener_modalidades_ht3_plus(guild, miembro or interaction.user) if guild else []
        if not opciones_ht3:
            return await interaction.response.send_message(
                "🔒 Acceso denegado: necesitas tener al menos un rol **LT3** o superior (`LT3`, `MT3`, `HT3`, `LT2`, `MT2`, `HT2`, `LT1`, `MT1`, `HT1`) en alguna modalidad.",
                ephemeral=True,
            )

        categoria_id = interaction.channel.category.id if (interaction.channel and interaction.channel.category) else None
        await interaction.response.send_message(
            "⚠️ **Advertencia:** solo puedes escoger un **High Test HT3+** de **una sola modalidad**. "
            "Al crear tu sala, se aplicará un **cooldown de 1 semana** y **NO podrás hacer el test HT3+ de ninguna otra modalidad** hasta cumplirlo.\n\n"
            "👑 Selecciona la modalidad en la que tienes **LT3+** y deseas ser testeado:",
            view=SeleccionModalidadHT3View(opciones_ht3, categoria_id),
            ephemeral=True,
        )


class WaitlistView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Unirse a la Waitlist", style=discord.ButtonStyle.primary, custom_id="wl_unirse")
    async def unirse(self, interaction: discord.Interaction, button: discord.ui.Button):
        canal, guild, user = interaction.channel, interaction.guild, interaction.user
        motivo_ban = db_data["banned"].get(str(user.id))
        if motivo_ban is not None:
            return await interaction.response.send_message(f"⛔ Tienes bloqueado el acceso a las waitlists.\n• **Motivo:** {motivo_ban}", ephemeral=True)

        estado = waitlists_abiertas.get(canal.id)
        if estado is None:
            return await interaction.response.send_message("🔒 La waitlist está cerrada en este momento.", ephemeral=True)

        modo_id, modo_display = detectar_modalidad(canal.name)
        if user.id in estado["queue"]:
            return await interaction.response.send_message(f"ℹ️ Ya estás en la cola (posición **#{estado['queue'].index(user.id) + 1}**).", ephemeral=True)

        limite = obtener_limite_cola(canal.id)
        if len(estado["queue"]) >= limite:
            return await interaction.response.send_message(f"⛔ La waitlist de **{modo_display}** está llena (`{len(estado['queue'])}/{limite}`).", ephemeral=True)

        canal_activo = jugador_tiene_test_activo(guild, user.id)
        if canal_activo:
            return await interaction.response.send_message(f"⚠️ Ya tienes un test activo en {canal_activo.mention}.", ephemeral=True)

        if modo_id:
            fin_cd = obtener_cooldown(user.id, modo_id)
            if fin_cd:
                ts = int(fin_cd.timestamp())
                return await interaction.response.send_message(
                    f"⏳ Estás en cooldown para **{modo_display}**. Podrás volver a entrar <t:{ts}:R> (<t:{ts}:f>).", ephemeral=True
                )

        await interaction.response.defer(ephemeral=True)
        perfil = await obtener_registro_supabase(user.id, refrescar_mojang=True)
        if not perfil:
            ch_reg = buscar_canal_por_nombre(guild, "registro")
            return await interaction.followup.send(f"⚠️ Primero verifica tu cuenta en {ch_reg.mention if ch_reg else '`#registro`'}.", ephemeral=True)

        estado_actual = waitlists_abiertas.get(canal.id)
        if estado_actual is None:
            return await interaction.followup.send("🔒 La waitlist se acaba de cerrar.", ephemeral=True)
        if user.id in estado_actual["queue"]:
            return await interaction.followup.send(f"ℹ️ Ya estás en la cola (posición **#{estado_actual['queue'].index(user.id) + 1}**).", ephemeral=True)
        if len(estado_actual["queue"]) >= obtener_limite_cola(canal.id):
            return await interaction.followup.send("⛔ La waitlist se acaba de llenar.", ephemeral=True)

        estado_actual["queue"].append(user.id)
        await interaction.followup.send(
            f"✅ Entraste a la waitlist de **{modo_display}** como **`{perfil['username']}`** (`{perfil['region']}`) — posición **#{len(estado_actual['queue'])}**.",
            ephemeral=True,
        )
        await actualizar_paneles_cola(guild, canal)
        await guardar_db(guild)

    @discord.ui.button(label="Salir", style=discord.ButtonStyle.danger, custom_id="wl_salir")
    async def salir(self, interaction: discord.Interaction, button: discord.ui.Button):
        canal, guild = interaction.channel, interaction.guild
        estado = waitlists_abiertas.get(canal.id)
        if not estado or interaction.user.id not in estado["queue"]:
            return await interaction.response.send_message("ℹ️ No estás en esta waitlist.", ephemeral=True)
        estado["queue"].remove(interaction.user.id)
        await interaction.response.send_message("Saliste de la waitlist.", ephemeral=True)
        await actualizar_paneles_cola(guild, canal)
        await guardar_db(guild)

    @discord.ui.button(label="Abrir Queue", style=discord.ButtonStyle.secondary, custom_id="wl_abrir")
    async def abrir_queue(self, interaction: discord.Interaction, button: discord.ui.Button):
        canal, guild = interaction.channel, interaction.guild
        if not es_tester_de_canal(interaction.user, canal.id):
            return await interaction.response.send_message("❌ Solo los Testers de esta modalidad pueden abrir la queue.", ephemeral=True)
        modo_id, modo_display = detectar_modalidad(canal.name)
        if not modo_id:
            return await interaction.response.send_message("❌ No detecté la modalidad en el nombre de este canal.", ephemeral=True)
        if canal.id in waitlists_abiertas:
            return await interaction.response.send_message("ℹ️ Esta waitlist ya está abierta.", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        rol_tester, rol_ping, limite = obtener_rol_tester(guild, canal), obtener_rol_ping(guild, canal), obtener_limite_cola(canal.id)
        nombre_ch_testers = f"testers-{modo_id}"
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True, embed_links=True),
            interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True),
        }
        if rol_tester:
            overwrites[rol_tester] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)

        ch_testers = discord.utils.get(guild.text_channels, name=nombre_ch_testers)
        if not ch_testers:
            try:
                ch_testers = await guild.create_text_channel(
                    name=nombre_ch_testers, category=canal.category, overwrites=overwrites,
                    topic=f"waitlist_id={canal.id}|mode={modo_id}", reason=f"Queue abierta por {interaction.user}",
                )
            except discord.Forbidden:
                return await interaction.followup.send("❌ No tengo permiso de **Gestionar canales**.", ephemeral=True)
        else:
            try:
                await ch_testers.edit(topic=f"waitlist_id={canal.id}|mode={modo_id}")
            except Exception:
                pass

        ping_msg_id = None
        if rol_ping:
            try:
                msg_ping = await canal.send(
                    f"🔔 {rol_ping.mention} — La waitlist de **{modo_display}** está **abierta**.",
                    allowed_mentions=discord.AllowedMentions(roles=True),
                )
                ping_msg_id = msg_ping.id
            except Exception:
                pass

        waitlists_abiertas[canal.id] = {"queue": [], "tester_channel_id": ch_testers.id, "ping_msg_id": ping_msg_id}
        tester_a_waitlist[ch_testers.id] = canal.id
        await ch_testers.send(
            content=rol_tester.mention if rol_tester else interaction.user.mention,
            embed=embed_panel_testers(modo_display, [], limite), view=TesterQueueView(),
        )
        await actualizar_paneles_cola(guild, canal)
        await guardar_db(guild)
        nota_ping = f" Se notificó a {rol_ping.mention}." if rol_ping else " ⚠️ Sin rol de ping detectado (ejecuta `!panelpings` o `!setping`)."
        await interaction.followup.send(f"✅ Queue de **{modo_display}** abierta. Panel en {ch_testers.mention}.{nota_ping}", ephemeral=True)

    @discord.ui.button(label="Cerrar Queue", style=discord.ButtonStyle.secondary, custom_id="wl_cerrar")
    async def cerrar_queue(self, interaction: discord.Interaction, button: discord.ui.Button):
        canal, guild = interaction.channel, interaction.guild
        if not es_tester_de_canal(interaction.user, canal.id):
            return await interaction.response.send_message("❌ Solo los Testers de esta modalidad pueden cerrar la queue.", ephemeral=True)
        estado = waitlists_abiertas.pop(canal.id, None)
        if not estado:
            return await interaction.response.send_message("ℹ️ Esta waitlist ya estaba cerrada.", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        if estado.get("ping_msg_id"):
            try:
                await canal.get_partial_message(estado["ping_msg_id"]).delete()
            except Exception:
                pass
        ch_tester_id = estado.get("tester_channel_id")
        if ch_tester_id:
            tester_a_waitlist.pop(ch_tester_id, None)
            ch_tester = guild.get_channel(ch_tester_id)
            if ch_tester:
                try:
                    await ch_tester.delete(reason=f"Queue cerrada por {interaction.user}")
                except Exception:
                    pass
        await actualizar_paneles_cola(guild, canal)
        await guardar_db(guild)
        await interaction.followup.send("Queue cerrada correctamente.", ephemeral=True)


class TesterQueueView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Atender Siguiente", style=discord.ButtonStyle.primary, custom_id="tester_atender")
    async def atender(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild, tester = interaction.guild, interaction.user
        wl_id = tester_a_waitlist.get(interaction.channel.id)
        if not wl_id:
            topic = parsear_topic(interaction.channel.topic)
            if "waitlist_id" in topic:
                wl_id = int(topic["waitlist_id"])
                tester_a_waitlist[interaction.channel.id] = wl_id

        if not wl_id or wl_id not in waitlists_abiertas:
            return await interaction.response.send_message("❌ Esta queue no está activa.", ephemeral=True)
        if not es_tester_de_canal(tester, wl_id):
            return await interaction.response.send_message("❌ No tienes permiso de Tester para esta modalidad.", ephemeral=True)

        test_previo = tester_tiene_test_activo(guild, tester.id)
        if test_previo:
            return await interaction.response.send_message(f"⚠️ Ya estás atendiendo un test en {test_previo.mention}.", ephemeral=True)

        estado = waitlists_abiertas[wl_id]
        if not estado["queue"]:
            return await interaction.response.send_message("ℹ️ No hay jugadores esperando en la cola.", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        wl_channel = guild.get_channel(wl_id)
        modo_id, modo_display = detectar_modalidad(wl_channel.name) if wl_channel else ("test", "Test")

        jugador = None
        while estado["queue"]:
            uid = estado["queue"].pop(0)
            if str(uid) in db_data["banned"]:
                continue
            miembro = guild.get_member(uid)
            if miembro:
                jugador = miembro
                break

        if not jugador:
            if wl_channel:
                await actualizar_paneles_cola(guild, wl_channel)
            await guardar_db(guild)
            return await interaction.followup.send("ℹ️ Los usuarios en cola ya no estaban disponibles.", ephemeral=True)

        perfil = await obtener_registro_supabase(jugador.id, refrescar_mojang=True)
        nick = perfil["username"] if perfil else ""
        region = perfil["region"] if perfil else ""
        es_prem = bool(perfil.get("is_premium")) if perfil else False
        avatar_ref = (perfil["mc_uuid"] if (es_prem and perfil.get("mc_uuid")) else nick) if perfil else ""

        nombre_limpio = "".join(c for c in jugador.name.lower() if c.isalnum())[:12] or "player"
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True, embed_links=True, read_message_history=True),
            tester: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
            jugador: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
        }

        try:
            ch_test = await guild.create_text_channel(
                name=f"test-{modo_id}-{nombre_limpio}",
                category=wl_channel.category if wl_channel else interaction.channel.category,
                overwrites=overwrites,
                topic=construir_topic({"uid": jugador.id, "tid": tester.id, "mode": modo_id, "nick": nick, "region": region}),
                reason=f"Test 1 a 1 ({modo_display}) entre {tester} y {jugador}",
            )
        except discord.Forbidden:
            estado["queue"].insert(0, jugador.id)
            return await interaction.followup.send("❌ No tengo permiso de **Gestionar canales**.", ephemeral=True)

        tests_activos[ch_test.id] = {"user_id": jugador.id, "tester_id": tester.id, "mode": modo_id, "nick": nick, "region": region}
        datos_txt = f"• **Username:** `{nick}` ({'Premium' if es_prem else 'No-Premium'})\n• **Región:** `{region}`" if nick else "⚠️ *Sin registro detectado.*"
        embed_inicio = discord.Embed(
            title=f"⚔️ Evaluación — {modo_display}",
            description=f"\u200b\n• **Jugador:** {jugador.mention}\n• **Tester:** {tester.mention}\n{datos_txt}\n\nCuando finalice el combate, el tester usará **Entregar Tier**.",
            color=COLOR_BLURPLE,
        )
        if avatar_ref:
            embed_inicio.set_thumbnail(url=f"https://mc-heads.net/avatar/{quote(avatar_ref, safe='')}/128")

        await ch_test.send(content=f"{tester.mention} {jugador.mention}", embed=embed_inicio, view=TestChannelView())
        if wl_channel:
            await actualizar_paneles_cola(guild, wl_channel)
        await guardar_db(guild)
        await interaction.followup.send(f"✅ Canal privado creado: {ch_test.mention}", ephemeral=True)


class TestChannelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Entregar Tier", style=discord.ButtonStyle.success, custom_id="test_entregar")
    async def entregar_tier(self, interaction: discord.Interaction, button: discord.ui.Button):
        info = obtener_datos_test(interaction.channel)
        if not info:
            return await interaction.response.send_message("❌ No encontré información de este test.", ephemeral=True)
        if interaction.user.id != info["tester_id"] and not es_staff(interaction.user):
            return await interaction.response.send_message("❌ Solo el Tester asignado puede entregar el tier.", ephemeral=True)
        await interaction.response.send_message(
            "Selecciona el tier obtenido en la waitlist (**LT5** hasta **MT3**):",
            view=SeleccionTierWaitlistView(info), ephemeral=True,
        )

    @discord.ui.button(label="AFK (6h)", style=discord.ButtonStyle.secondary, custom_id="test_afk")
    async def marcar_afk(self, interaction: discord.Interaction, button: discord.ui.Button):
        info = obtener_datos_test(interaction.channel)
        if not info:
            return await interaction.response.send_message("❌ No encontré información de este test.", ephemeral=True)
        if interaction.user.id != info["tester_id"] and not es_staff(interaction.user):
            return await interaction.response.send_message("❌ Solo el Tester asignado puede marcar AFK.", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        nombre_modo = MODOS_SUPABASE.get(info["mode"], info["mode"])
        await aplicar_cooldown(interaction.guild, info["user_id"], info["mode"], COOLDOWN_AFK_HORAS)
        await enviar_log(
            interaction.guild, f"⏰ Test Cerrado por AFK — {nombre_modo}",
            f"**Jugador:** <@{info['user_id']}>\n**Tester:** <@{info['tester_id']}>\n**Cooldown:** 6 horas",
            color=discord.Color.orange(),
        )
        tests_activos.pop(interaction.channel.id, None)
        await interaction.followup.send("Cooldown de 6h aplicado. Cerrando canal...", ephemeral=True)
        try:
            await interaction.channel.send(f"⏰ <@{info['user_id']}> marcado como **AFK** (cooldown de 6h). Cerrando en 5 segundos...")
            await asyncio.sleep(5)
            await interaction.channel.delete(reason="Jugador AFK")
        except Exception:
            pass

    @discord.ui.button(label="Cancelar Test", style=discord.ButtonStyle.danger, custom_id="test_cancelar")
    async def cancelar_test(self, interaction: discord.Interaction, button: discord.ui.Button):
        info = obtener_datos_test(interaction.channel)
        if not info:
            return await interaction.response.send_message("❌ No encontré información de este test.", ephemeral=True)
        if interaction.user.id != info["tester_id"] and not es_staff(interaction.user):
            return await interaction.response.send_message("❌ Solo el Tester asignado puede cancelar el test.", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        nombre_modo = MODOS_SUPABASE.get(info["mode"], info["mode"])
        await enviar_log(
            interaction.guild, f"❌ Test Cancelado — {nombre_modo}",
            f"**Jugador:** <@{info['user_id']}>\n**Tester:** <@{info['tester_id']}>\n**Cooldown:** Ninguno",
            color=COLOR_CARMESI,
        )
        tests_activos.pop(interaction.channel.id, None)
        await interaction.followup.send("Test cancelado sin cooldown. Cerrando canal...", ephemeral=True)
        try:
            await interaction.channel.send("❌ Test cancelado (sin cooldown). Cerrando en 5 segundos...")
            await asyncio.sleep(5)
            await interaction.channel.delete(reason="Test cancelado")
        except Exception:
            pass


# ==========================================
# TAREA AUTOMÁTICA DE SINCRONIZACIÓN PREMIUM
# ==========================================
@tasks.loop(hours=SYNC_PREMIUM_HORAS)
async def sincronizar_premium_loop():
    revisados, cambios, error = await sincronizar_nicks_premium()
    if error:
        print(f"⚠️ Error en sincronización Premium automática: {error}")
    else:
        print(f"💎 Auto-Sync Premium completado: {revisados} cuenta(s), {len(cambios)} cambio(s).")


@sincronizar_premium_loop.before_loop
async def before_sync_loop():
    await bot.wait_until_ready()


# ==========================================
# COMANDOS PARA JUGADORES Y STAFF
# ==========================================
@bot.command(aliases=["perfil"])
async def tiers(ctx: commands.Context, objetivo: Union[discord.Member, str, None] = None):
    if isinstance(objetivo, discord.Member):
        datos, etiqueta = await obtener_perfil_completo_supabase(user_id=objetivo.id), objetivo.mention
    elif isinstance(objetivo, str):
        datos, etiqueta = await obtener_perfil_completo_supabase(nick_busqueda=objetivo.strip()), f"`{objetivo.strip()}`"
    else:
        datos, etiqueta = await obtener_perfil_completo_supabase(user_id=ctx.author.id), ctx.author.mention

    if not datos:
        return await ctx.send(f"ℹ️ No encontré un perfil registrado para {etiqueta}.")

    nick, region, es_prem = datos["username"], datos["region"], datos["is_premium"]
    avatar_ref = datos["mc_uuid"] if (es_prem and datos.get("mc_uuid")) else nick
    lista_tiers = sorted(
        datos.get("tiers", []),
        key=lambda x: ORDEN_MODOS.index(x["gamemode_id"]) if x.get("gamemode_id") in ORDEN_MODOS else 999,
    )
    bloque_tiers = (
        "\n".join(
            f"• **{MODOS_SUPABASE.get(t.get('gamemode_id', ''), t.get('gamemode_id', '').upper())}:** "
            f"`{t.get('tier_code', 'Unranked')}`" + (" *(Retirado)*" if t.get("is_retired") else "")
            for t in lista_tiers
        )
        if lista_tiers
        else "*Sin tiers registrados todavía (Unranked).*"
    )
    embed = discord.Embed(
        title=f"Perfil PvP — {nick}",
        description=f"\u200b\n• **Región:** `{region}`\n• **Cuenta:** {'Premium' if es_prem else 'No-Premium'}\n\n**Tiers ({len(lista_tiers)})**\n{bloque_tiers}",
        color=COLOR_BLURPLE,
    )
    embed.set_thumbnail(url=f"https://mc-heads.net/avatar/{quote(avatar_ref, safe='')}/128")
    await ctx.send(embed=embed)


@bot.command(aliases=["cd"])
async def cooldowns(ctx: commands.Context, miembro: discord.Member = None):
    objetivo = miembro or ctx.author
    prefijo, ahora, activos = f"{objetivo.id}:", datetime.now(timezone.utc), []
    for clave, iso_str in list(db_data["cooldowns"].items()):
        if not clave.startswith(prefijo):
            continue
        modo_id = clave.split(":", 1)[1]
        try:
            fin = datetime.fromisoformat(iso_str)
            if fin > ahora:
                nombre_modo = "HT3+ (Global)" if modo_id == "ht3" else MODOS_SUPABASE.get(modo_id, modo_id.upper())
                ts = int(fin.timestamp())
                activos.append((modo_id, f"• **{nombre_modo}:** termina <t:{ts}:R> (<t:{ts}:f>)"))
            else:
                db_data["cooldowns"].pop(clave, None)
        except Exception:
            db_data["cooldowns"].pop(clave, None)

    activos.sort(key=lambda x: ORDEN_MODOS.index(x[0]) if x[0] in ORDEN_MODOS else 999)
    embed = discord.Embed(
        title=f"⏳ Cooldowns — {objetivo.display_name}",
        description="\u200b\n" + ("\n".join(l for _, l in activos) if activos else "✅ Sin cooldowns activos."),
        color=COLOR_CARMESI if activos else COLOR_ACTIVO,
    )
    await ctx.send(embed=embed)


@bot.command()
async def registro(ctx: commands.Context):
    if not es_staff(ctx.author):
        return await ctx.send("❌ No tienes permisos para usar `!registro`.")
    try:
        await ctx.message.delete()
    except Exception:
        pass
    await ctx.channel.send(embed=embed_panel_registro(ctx.guild), view=RegistroView())


@bot.command()
async def panelpings(ctx: commands.Context):
    if not es_staff(ctx.author):
        return await ctx.send("❌ No tienes permisos para usar `!panelpings`.")
    try:
        await ctx.message.delete()
    except Exception:
        pass

    creados = []
    error_perm = False
    for modo_id, modo_display, _, _ in MODOS_PING_PANEL:
        if not buscar_rol_ping_modalidad(ctx.guild, modo_id):
            try:
                nuevo = await ctx.guild.create_role(
                    name=f"Ping {modo_display}",
                    mentionable=False,
                    reason="Auto-creación de roles de ping para waitlists",
                )
                creados.append(nuevo.name)
            except discord.Forbidden:
                error_perm = True
                break
            except Exception:
                pass

    await ctx.channel.send(embed=embed_panel_pings(), view=PingRolesView())
    if creados:
        aviso = await ctx.channel.send(f"✅ Se crearon automáticamente **{len(creados)}** rol(es): `{'`, `'.join(creados)}`.")
        await asyncio.sleep(10)
        try:
            await aviso.delete()
        except Exception:
            pass
    elif error_perm:
        aviso = await ctx.channel.send("⚠️ No pude crear los roles de ping faltantes (revisa que el bot tenga permiso de **Gestionar roles**).")
        await asyncio.sleep(10)
        try:
            await aviso.delete()
        except Exception:
            pass


@bot.command()
async def panelht3(ctx: commands.Context):
    if not es_staff(ctx.author):
        return await ctx.send("❌ No tienes permisos para usar `!panelht3`.")
    try:
        await ctx.message.delete()
    except Exception:
        pass
    await ctx.channel.send(embed=embed_panel_ht3(), view=SolicitudHT3View())


@bot.command()
async def settier(ctx: commands.Context, miembro: discord.Member = None, modalidad: str = None, tier: str = None):
    if not es_staff(ctx.author):
        return await ctx.send("❌ Solo Owners/Administradores pueden usar `!settier`.")
    if not miembro or not modalidad or not tier:
        return await ctx.send("⚠️ Uso: `!settier @usuario <modalidad> <tier>`")

    modo_id, nombre_modo = detectar_modalidad(modalidad)
    if not modo_id:
        return await ctx.send(f"❌ Modalidad no reconocida (`{modalidad}`).")
    tier_nuevo = tier.strip().upper()
    if tier_nuevo not in TIERS_VALIDOS:
        return await ctx.send(f"❌ Tier inválido (`{tier_nuevo}`).")

    perfil = await obtener_registro_supabase(miembro.id, refrescar_mojang=True)
    if not perfil:
        return await ctx.send(f"⚠️ {miembro.mention} no tiene su cuenta verificada en `#registro`.")

    web_ok, msg_web = await guardar_tier_supabase(
        miembro.id, perfil["username"], perfil["region"], modo_id, tier_nuevo,
        mc_uuid=perfil.get("mc_uuid"), is_premium=bool(perfil.get("is_premium")),
    )
    msg_rol = await actualizar_rol_tier_modalidad(ctx.guild, miembro, modo_id, tier_nuevo)
    await enviar_log(
        ctx.guild, f"🛠️ Tier Asignado Manualmente — {nombre_modo}",
        f"**Jugador:** {miembro.mention} (`{perfil['username']}`)\n**Admin:** {ctx.author.mention}\n**Tier:** `{tier_nuevo}`\n**Web:** {'OK' if web_ok else 'Advertencia'}",
        color=discord.Color.gold(),
    )
    await ctx.send(f"{msg_web}\n{msg_rol}")


@bot.command()
async def retire(ctx: commands.Context, miembro: discord.Member = None, modalidad: str = None):
    if not es_staff(ctx.author):
        return await ctx.send("❌ Solo Staff puede usar `!retire`.")
    if not miembro or not modalidad:
        return await ctx.send("⚠️ Uso: `!retire @usuario <modalidad>`")
    modo_id, nombre_modo = detectar_modalidad(modalidad)
    if not modo_id:
        return await ctx.send(f"❌ Modalidad no reconocida (`{modalidad}`).")
    perfil = await obtener_registro_supabase(miembro.id, refrescar_mojang=False)
    ok, msg = await actualizar_retiro_supabase(
        miembro.id, modo_id, True, perfil["username"] if perfil else None, perfil.get("mc_uuid") if perfil else None
    )
    if ok:
        await enviar_log(ctx.guild, f"📌 Tier Retirado — {nombre_modo}", f"**Jugador:** {miembro.mention}\n**Staff:** {ctx.author.mention}\n{msg}", color=discord.Color.light_grey())
    await ctx.send(msg)


@bot.command()
async def unretire(ctx: commands.Context, miembro: discord.Member = None, modalidad: str = None):
    if not es_staff(ctx.author):
        return await ctx.send("❌ Solo Staff puede usar `!unretire`.")
    if not miembro or not modalidad:
        return await ctx.send("⚠️ Uso: `!unretire @usuario <modalidad>`")
    modo_id, nombre_modo = detectar_modalidad(modalidad)
    if not modo_id:
        return await ctx.send(f"❌ Modalidad no reconocida (`{modalidad}`).")
    perfil = await obtener_registro_supabase(miembro.id, refrescar_mojang=False)
    ok, msg = await actualizar_retiro_supabase(
        miembro.id, modo_id, False, perfil["username"] if perfil else None, perfil.get("mc_uuid") if perfil else None
    )
    if ok:
        await enviar_log(ctx.guild, f"📌 Tier Reactivado — {nombre_modo}", f"**Jugador:** {miembro.mention}\n**Staff:** {ctx.author.mention}\n{msg}", color=COLOR_ACTIVO)
    await ctx.send(msg)


@bot.command()
async def removetier(ctx: commands.Context, miembro: discord.Member = None, modalidad: str = None):
    if not es_staff(ctx.author):
        return await ctx.send("❌ Solo Staff puede usar `!removetier`.")
    if not miembro or not modalidad:
        return await ctx.send("⚠️ Uso: `!removetier @usuario <modalidad>`")
    modo_id, nombre_modo = detectar_modalidad(modalidad)
    if not modo_id:
        return await ctx.send(f"❌ Modalidad no reconocida (`{modalidad}`).")
    perfil = await obtener_registro_supabase(miembro.id, refrescar_mojang=False)
    ok, msg_web = await eliminar_tier_supabase(
        miembro.id, modo_id, perfil["username"] if perfil else None, perfil.get("mc_uuid") if perfil else None
    )
    msg_rol = await quitar_rol_tier_modalidad(ctx.guild, miembro, modo_id)
    if ok:
        await enviar_log(ctx.guild, f"🗑️ Tier Eliminado — {nombre_modo}", f"**Jugador:** {miembro.mention}\n**Staff:** {ctx.author.mention}\n{msg_web}\n{msg_rol}", color=COLOR_CARMESI)
    await ctx.send("\n".join(x for x in (msg_web, msg_rol) if x))


@bot.command()
async def testban(ctx: commands.Context, miembro: discord.Member = None, *, motivo: str = "Sin motivo especificado"):
    if not es_staff(ctx.author):
        return await ctx.send("❌ Solo Staff puede usar `!testban`.")
    if not miembro:
        return await ctx.send("⚠️ Uso: `!testban @usuario [motivo]`")
    motivo_limpio = motivo.strip()[:140] or "Sin motivo especificado"
    db_data["banned"][str(miembro.id)] = motivo_limpio
    for wl_id, est in list(waitlists_abiertas.items()):
        if miembro.id in est["queue"]:
            est["queue"].remove(miembro.id)
            wl_ch = ctx.guild.get_channel(wl_id)
            if wl_ch:
                await actualizar_paneles_cola(ctx.guild, wl_ch)
    await guardar_db(ctx.guild)
    await enviar_log(ctx.guild, "⛔ Usuario Bloqueado de Waitlists", f"**Jugador:** {miembro.mention}\n**Staff:** {ctx.author.mention}\n**Motivo:** {motivo_limpio}", color=COLOR_CARMESI)
    await ctx.send(f"⛔ {miembro.mention} fue añadido a la **blacklist de tests**.\n• **Motivo:** {motivo_limpio}")


@bot.command()
async def testunban(ctx: commands.Context, miembro: discord.Member = None):
    if not es_staff(ctx.author):
        return await ctx.send("❌ Solo Staff puede usar `!testunban`.")
    if not miembro:
        return await ctx.send("⚠️ Uso: `!testunban @usuario`")
    if str(miembro.id) not in db_data["banned"]:
        return await ctx.send(f"ℹ️ {miembro.mention} no estaba en la blacklist.")
    db_data["banned"].pop(str(miembro.id), None)
    await guardar_db(ctx.guild)
    await enviar_log(ctx.guild, "✅ Usuario Desbloqueado", f"**Jugador:** {miembro.mention}\n**Staff:** {ctx.author.mention}", color=COLOR_ACTIVO)
    await ctx.send(f"✅ {miembro.mention} fue retirado de la **blacklist de tests**.")


@bot.command()
async def setping(ctx: commands.Context, rol_ping: Union[discord.Role, str, None] = None):
    if not es_staff(ctx.author):
        return await ctx.send("❌ No tienes permisos para usar `!setping`.")
    if rol_ping is None:
        return await ctx.send("⚠️ Uso: `!setping @RolPing` o `!setping off`")
    if isinstance(rol_ping, str):
        if rol_ping.lower() in ("off", "none", "ninguno", "quitar"):
            db_data["ping_roles"][str(ctx.channel.id)] = 0
            await guardar_db(ctx.guild)
            return await ctx.send(f"🔕 Ping automático **desactivado** para {ctx.channel.mention}.")
        return await ctx.send("⚠️ Menciona un rol válido o escribe `!setping off`.")
    db_data["ping_roles"][str(ctx.channel.id)] = rol_ping.id
    await guardar_db(ctx.guild)
    await ctx.send(f"🔔 Rol de ping para {ctx.channel.mention} configurado en {rol_ping.mention}.")


@bot.command()
async def setlimite(ctx: commands.Context, limite: int = None):
    if not es_staff(ctx.author):
        return await ctx.send("❌ No tienes permisos para usar `!setlimite`.")
    if limite is None or limite < 1 or limite > 100:
        return await ctx.send("⚠️ Uso: `!setlimite <1-100>`")
    db_data["queue_limits"][str(ctx.channel.id)] = limite
    await guardar_db(ctx.guild)
    await actualizar_paneles_cola(ctx.guild, ctx.channel)
    await ctx.send(f"✅ Límite de cola para {ctx.channel.mention} actualizado a **`{limite}`**.")


@bot.command()
async def sincronizarnicks(ctx: commands.Context):
    if not es_staff(ctx.author):
        return await ctx.send("❌ Solo Staff puede usar `!sincronizarnicks`.")
    aviso = await ctx.send("🔄 Revisando cuentas Premium en Mojang...")
    revisados, cambios, error = await sincronizar_nicks_premium(guild_log=ctx.guild)
    if error:
        return await aviso.edit(content=f"⚠️ Error: `{error}`")
    if not cambios:
        return await aviso.edit(content=f"✅ Revisión lista (**{revisados}** cuenta(s) Premium). Todos al día.")
    detalle = "\n".join(f"• `{v}` → **`{n}`**" for v, n, _ in cambios)
    await aviso.edit(content=f"✅ Se actualizaron **{len(cambios)}** nick(s) Premium:\n{detalle}")


@bot.command()
async def vincularpremium(ctx: commands.Context):
    if not es_staff(ctx.author):
        return await ctx.send("❌ Solo Staff puede usar `!vincularpremium`.")
    if not SUPABASE_URL or not SUPABASE_KEY:
        return await ctx.send("⚠️ Falta configurar `SUPABASE_KEY`.")
    aviso = await ctx.send("🔍 Buscando cuentas Premium sin UUID en la base de datos...")
    vinculados = revisados = 0
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=180)) as session:
            async with session.get(
                f"{SUPABASE_URL}/rest/v1/players?mc_uuid=is.null&select=id,username,discord_id",
                headers=headers_supabase(),
            ) as resp:
                if resp.status != 200:
                    return await aviso.edit(content=f"⚠️ Error leyendo `players` ({resp.status}).")
                filas = await resp.json()

            for fila in filas:
                nick = (fila.get("username") or "").strip()
                if not nick:
                    continue
                revisados += 1
                mc_uuid, nick_oficial = await consultar_mojang_por_nick(session, nick)
                if mc_uuid:
                    async with session.patch(
                        f"{SUPABASE_URL}/rest/v1/players?id=eq.{fila['id']}",
                        headers=headers_supabase(prefer="return=representation"),
                        json={"username": nick_oficial, "mc_uuid": mc_uuid, "is_premium": True},
                    ) as r_upd:
                        if r_upd.status in (200, 201, 204):
                            vinculados += 1
                    if fila.get("discord_id"):
                        await session.patch(
                            f"{SUPABASE_URL}/rest/v1/discord_profiles?discord_id=eq.{fila['discord_id']}",
                            headers=headers_supabase(),
                            json={"username": nick_oficial, "mc_uuid": mc_uuid, "is_premium": True},
                        )
                await asyncio.sleep(0.6)

        await aviso.edit(content=f"✅ Escaneo terminado: **{revisados}** jugadores revisados, **{vinculados}** cuenta(s) Premium vinculadas al Auto-Sync.")
    except Exception as e:
        await aviso.edit(content=f"⚠️ Error vinculando cuentas: `{e}`")


@bot.command()
async def nopremium(ctx: commands.Context, miembro: discord.Member = None):
    if not es_staff(ctx.author):
        return await ctx.send("❌ Solo Staff puede usar `!nopremium`.")
    if not miembro or not SUPABASE_URL or not SUPABASE_KEY:
        return await ctx.send("⚠️ Uso: `!nopremium @usuario` (y verifica `SUPABASE_KEY`).")
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            for tabla in ("discord_profiles", "players"):
                await session.patch(
                    f"{SUPABASE_URL}/rest/v1/{tabla}?discord_id=eq.{miembro.id}",
                    headers=headers_supabase(prefer="return=representation"),
                    json={"mc_uuid": None, "is_premium": False},
                )
        await ctx.send(f"✅ {miembro.mention} pasó a modo **No-Premium**.")
    except Exception as e:
        await ctx.send(f"⚠️ Error en Supabase: `{e}`")


@bot.command()
async def resetregistro(ctx: commands.Context, miembro: discord.Member = None):
    if not es_staff(ctx.author):
        return await ctx.send("❌ Solo Staff puede usar `!resetregistro`.")
    if not miembro or not SUPABASE_URL or not SUPABASE_KEY:
        return await ctx.send("⚠️ Uso: `!resetregistro @usuario` (y verifica `SUPABASE_KEY`).")
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            await session.delete(f"{SUPABASE_URL}/rest/v1/discord_profiles?discord_id=eq.{miembro.id}", headers=headers_supabase())
            await session.patch(
                f"{SUPABASE_URL}/rest/v1/players?discord_id=eq.{miembro.id}",
                headers=headers_supabase(), json={"mc_uuid": None, "is_premium": False},
            )
        await ctx.send(f"🔓 Registro de {miembro.mention} reiniciado. Ya puede verificar su cuenta en `#registro`.")
    except Exception as e:
        await ctx.send(f"⚠️ Error en Supabase: `{e}`")


@bot.command()
async def instalarwaitlists(ctx: commands.Context):
    if not es_staff(ctx.author):
        return await ctx.send("❌ Solo Staff puede usar este comando.")
    instalados = []
    for canal in ctx.guild.text_channels:
        if "waitlist" not in canal.name.lower():
            continue
        modo_id, modo_display = detectar_modalidad(canal.name)
        if not modo_id:
            continue
        rol_tester, limite = obtener_rol_tester(ctx.guild, canal), obtener_limite_cola(canal.id)
        try:
            await canal.send(embed=embed_waitlist_cerrada(modo_display, rol_tester, limite), view=WaitlistView())
            instalados.append(f"• {canal.mention} → **{modo_display}** ({rol_tester.mention if rol_tester else '⚠️ Sin rol'})")
        except discord.Forbidden:
            instalados.append(f"• {canal.mention} → ❌ Sin permisos")
    await guardar_db(ctx.guild)
    if not instalados:
        return await ctx.send("⚠️ No encontré canales con `waitlist` en el nombre.")
    await ctx.send(embed=discord.Embed(title="✅ Waitlists Instaladas", description="\n".join(instalados), color=COLOR_ACTIVO))


@bot.command()
async def panel(ctx: commands.Context, rol_tester: discord.Role = None):
    if not es_staff(ctx.author):
        return await ctx.send("❌ No tienes permisos para usar `!panel`.")
    _, modo_display = detectar_modalidad(ctx.channel.name)
    modo_display = modo_display or ctx.channel.name
    if rol_tester:
        db_data["tester_roles"][str(ctx.channel.id)] = rol_tester.id
        await guardar_db(ctx.guild)
    else:
        rol_tester = obtener_rol_tester(ctx.guild, ctx.channel)
    try:
        await ctx.message.delete()
    except Exception:
        pass
    await ctx.channel.send(embed=embed_waitlist_cerrada(modo_display, rol_tester, obtener_limite_cola(ctx.channel.id)), view=WaitlistView())


@bot.command()
async def settester(ctx: commands.Context, rol_tester: discord.Role = None):
    if not es_staff(ctx.author):
        return await ctx.send("❌ No tienes permisos para usar `!settester`.")
    if not rol_tester:
        return await ctx.send("⚠️ Uso: `!settester @RolTester`")
    db_data["tester_roles"][str(ctx.channel.id)] = rol_tester.id
    await guardar_db(ctx.guild)
    await actualizar_paneles_cola(ctx.guild, ctx.channel)
    await ctx.send(f"✅ Rol de Tester para {ctx.channel.mention} actualizado a {rol_tester.mention}.")


@bot.command()
async def quitarcooldown(ctx: commands.Context, miembro: discord.Member = None, modalidad: str = None):
    if not es_staff(ctx.author) and not any("tester" in r.name.lower() for r in ctx.author.roles):
        return await ctx.send("❌ Solo Staff o Testers pueden quitar cooldowns.")
    if not miembro:
        return await ctx.send("⚠️ Uso: `!quitarcooldown @usuario` o `!quitarcooldown @usuario sword` o `!quitarcooldown @usuario ht3`")
    eliminados = 0
    if modalidad:
        clave = f"{miembro.id}:ht3" if modalidad.lower() == "ht3" else f"{miembro.id}:{detectar_modalidad(modalidad)[0] or modalidad.lower()}"
        if clave in db_data["cooldowns"]:
            db_data["cooldowns"].pop(clave, None)
            eliminados = 1
    else:
        for k in [k for k in db_data["cooldowns"] if k.startswith(f"{miembro.id}:")]:
            db_data["cooldowns"].pop(k, None)
            eliminados += 1
    await guardar_db(ctx.guild)
    await ctx.send(f"✅ Se eliminaron **{eliminados}** cooldown(s) de {miembro.mention}." if eliminados else f"ℹ️ {miembro.mention} no tenía cooldowns activos.")


@bot.command()
async def debug(ctx: commands.Context):
    guild = ctx.guild
    rol_tester, rol_ping = obtener_rol_tester(guild, ctx.channel), obtener_rol_ping(guild, ctx.channel)
    modo_id, modo_display = detectar_modalidad(ctx.channel.name)
    ch_res, ch_high = buscar_canal_por_nombre(guild, "results", excluir="high"), buscar_canal_high_results(guild)
    rol_high = buscar_rol_high_results(guild)
    ch_reg = buscar_canal_por_nombre(guild, "registro")
    perms = ctx.channel.permissions_for(guild.me)

    embed = discord.Embed(title="🔧 Debug — PvP Players", color=discord.Color.purple())
    embed.add_field(name="Rol Tester", value=f"✅ {rol_tester.mention}" if rol_tester else "❌ Sin rol", inline=True)
    embed.add_field(name="Rol Ping Queue", value=f"🔔 {rol_ping.mention}" if rol_ping else "🔕 Sin ping", inline=True)
    embed.add_field(name="Rol High Results", value=f"👑 {rol_high.mention}" if rol_high else "ℹ️ Sin rol", inline=True)
    embed.add_field(name="Modalidad", value=f"✅ {modo_display}" if modo_id else "❌ No detectada", inline=True)
    embed.add_field(name="Canal registro", value=f"✅ {ch_reg.mention}" if ch_reg else "⚠️ Crea `#registro`", inline=True)
    embed.add_field(name="Canales Results", value=f"Results: {ch_res.mention if ch_res else '❌'}\nHigh: {ch_high.mention if ch_high else '❌ Crea `#high-results`'}", inline=True)
    embed.add_field(name="Supabase & Auto-Sync", value=f"DB: {'✅' if (SUPABASE_URL and SUPABASE_KEY) else '❌'} | Sync: {'✅' if sincronizar_premium_loop.is_running() else '⚠️'} ({SYNC_PREMIUM_HORAS}h)", inline=True)
    embed.add_field(name="Blacklist / Colas", value=f"Baneados: `{len(db_data['banned'])}` | Abiertas: `{len(waitlists_abiertas)}`", inline=True)
    embed.add_field(name="Permisos Bot", value=f"Canales: {'✅' if perms.manage_channels else '❌'} | Roles: {'✅' if perms.manage_roles else '❌'} | Mencionar: {'✅' if perms.mention_everyone else '❌'} | Reacciones: {'✅' if perms.add_reactions else '❌'}", inline=False)
    await ctx.send(embed=embed)


# ==========================================
# INICIO DEL BOT
# ==========================================
@bot.event
async def on_ready():
    if not getattr(bot, "views_loaded", False):
        bot.add_view(RegistroView())
        bot.add_view(PingRolesView())
        bot.add_view(WaitlistView())
        bot.add_view(TesterQueueView())
        bot.add_view(TestChannelView())
        bot.add_view(SolicitudHT3View())
        bot.add_view(HT3ChannelView())
        bot.views_loaded = True

    await bot.change_presence(activity=discord.Activity(type=discord.ActivityType.watching, name=BOT_STATUS_TEXT))
    for guild in bot.guilds:
        await cargar_db(guild)
        await restaurar_estado_servidor(guild)
    if not sincronizar_premium_loop.is_running():
        sincronizar_premium_loop.start()
    print(f"✅ Bot conectado como {bot.user} (ID: {bot.user.id})")


if __name__ == "__main__":
    keep_alive()
    if not DISCORD_TOKEN:
        raise RuntimeError("Falta la variable de entorno DISCORD_TOKEN.")
    bot.run(DISCORD_TOKEN)
