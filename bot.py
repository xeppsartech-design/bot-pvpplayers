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
SYNC_PREMIUM_HORAS = 6

COLOR_CARMESI = discord.Color.from_rgb(237, 28, 64)
COLOR_ACTIVO = discord.Color.from_rgb(46, 204, 113)
COLOR_BLURPLE = discord.Color.from_rgb(88, 101, 242)

# Orden importante: modalidades compuestas antes que las simples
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

MODOS_SUPABASE = {codigo: nombre for codigo, nombre, _ in MODOS_CONFIG}
ORDEN_MODOS = [codigo for codigo, _, _ in MODOS_CONFIG]

TIERS_VALIDOS = [
    "HT1", "MT1", "LT1",
    "HT2", "MT2", "LT2",
    "HT3", "MT3", "LT3",
    "HT4", "MT4", "LT4",
    "HT5", "MT5", "LT5",
]

HIGH_TIERS = {"HT3", "LT2", "MT2", "HT2", "LT1", "MT1", "HT1"}
TIERS_REQUISITO_HT3 = {"MT3", "HT3", "LT2", "MT2", "HT2", "LT1", "MT1", "HT1"}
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
    "tester_roles": {},
    "ping_roles": {},
    "queue_limits": {},
    "cooldowns": {},
    "banned": {},
    "active_queues": {},
}

waitlists_abiertas = {}
tester_a_waitlist = {}
tests_activos = {}
ht3_creando: set[int] = set()
db_lock = asyncio.Lock()


def detectar_modalidad(nombre_canal: str):
    nombre = nombre_canal.lower()
    for codigo, display, keywords in MODOS_CONFIG:
        if any(k in nombre for k in keywords):
            return codigo, display
    return None, None


def buscar_rol_tester_auto(guild: discord.Guild, gamemode_id: str):
    if not gamemode_id:
        return None
    keywords = []
    for codigo, _, kws in MODOS_CONFIG:
        if codigo == gamemode_id:
            keywords = kws
            break

    candidatos = [r for r in guild.roles if "tester" in r.name.lower()]
    for rol in candidatos:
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


def buscar_rol_ping_auto(guild: discord.Guild, gamemode_id: str):
    candidatos = [r for r in guild.roles if "ping" in r.name.lower()]
    if gamemode_id:
        keywords = []
        for codigo, _, kws in MODOS_CONFIG:
            if codigo == gamemode_id:
                keywords = kws
                break
        for rol in candidatos:
            rname = rol.name.lower()
            if gamemode_id == "smp" and "dsmp" in rname:
                continue
            if gamemode_id == "pot" and "neth" in rname:
                continue
            if gamemode_id == "mace" and "spear" in rname:
                continue
            if any(k in rname for k in keywords):
                return rol

    for rol in candidatos:
        rname = rol.name.lower()
        if "waitlist" in rname or "queue" in rname:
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
    if isinstance(val, int) and val > 0:
        return val
    return LIMITE_COLA_DEFAULT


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

    keywords = []
    for codigo, _, kws in MODOS_CONFIG:
        if codigo == gamemode_id:
            keywords = kws
            break

    for k in keywords:
        if re.search(rf"(?<![a-z0-9]){re.escape(k)}(?![a-z0-9])", rname):
            return True
    return False


def obtener_modalidades_ht3_plus(guild: discord.Guild, member: discord.Member) -> list[tuple[str, str, str]]:
    if not isinstance(member, discord.Member):
        return []

    encontradas = []
    vistas = set()

    for rol in member.roles:
        if rol.is_default():
            continue
        rname = rol.name.lower()
        if "tester" in rname or "ping" in rname:
            continue

        codigo_tier = extraer_tier_de_rol(rol.name)
        if codigo_tier not in TIERS_REQUISITO_HT3:
            continue

        modo_match = None
        for codigo_modo, nombre_modo in MODOS_SUPABASE.items():
            if rol_es_tier_de_modalidad(rol.name, codigo_modo):
                modo_match = (codigo_modo, nombre_modo)
                break

        if modo_match:
            gm_id, gm_display = modo_match
            if gm_id not in vistas:
                vistas.add(gm_id)
                encontradas.append((gm_id, gm_display, rol.name))
        else:
            clave_fallback = f"rol:{rol.id}"
            if clave_fallback not in vistas:
                vistas.add(clave_fallback)
                encontradas.append((f"rol_{rol.id}", rol.name, rol.name))

    encontradas.sort(key=lambda x: ORDEN_MODOS.index(x[0]) if x[0] in ORDEN_MODOS else 999)
    return encontradas


async def actualizar_rol_tier_modalidad(
    guild: discord.Guild, miembro: discord.Member | None, gamemode_id: str, tier_nuevo: str
) -> str:
    nombre_modo = MODOS_SUPABASE.get(gamemode_id, gamemode_id)
    rol_nuevo = None
    for r in guild.roles:
        if rol_es_tier_de_modalidad(r.name, gamemode_id) and extraer_tier_de_rol(r.name) == tier_nuevo:
            rol_nuevo = r
            break

    if not rol_nuevo:
        return f"ℹ️ No existe un rol para **{tier_nuevo} {nombre_modo}** en el servidor (ej: `{tier_nuevo} {nombre_modo}`)."
    if not miembro:
        return f"ℹ️ El jugador no está en el servidor para asignarle {rol_nuevo.mention}."

    ya_tenia = rol_nuevo in miembro.roles
    roles_viejos = [
        r for r in miembro.roles
        if r.id != rol_nuevo.id and rol_es_tier_de_modalidad(r.name, gamemode_id)
    ]
    roles_unranked = [
        r for r in miembro.roles
        if r.id != rol_nuevo.id and "unranked" in r.name.lower()
    ]
    roles_a_quitar = list({r.id: r for r in (roles_viejos + roles_unranked)}.values())

    try:
        if roles_a_quitar:
            await miembro.remove_roles(
                *roles_a_quitar, reason=f"Actualización de tier en {nombre_modo} a {tier_nuevo}"
            )
        if not ya_tenia:
            await miembro.add_roles(rol_nuevo, reason=f"Tier {tier_nuevo} en {nombre_modo}")
    except discord.Forbidden:
        return f"⚠️ No pude actualizar {rol_nuevo.mention} (sube el rol del bot por encima de los roles de tier y Unranked)."
    except Exception as e:
        return f"⚠️ Error actualizando roles: `{e}`"

    if roles_a_quitar:
        quitados = ", ".join(r.mention for r in roles_a_quitar)
        return f"🏅 Rol actualizado en **{nombre_modo}**: {quitados} → {rol_nuevo.mention}."
    if ya_tenia:
        return f"🏅 Mantiene el rol {rol_nuevo.mention}."
    return f"🏅 Rol {rol_nuevo.mention} asignado."


async def quitar_rol_tier_modalidad(
    guild: discord.Guild, miembro: discord.Member | None, gamemode_id: str
) -> str:
    nombre_modo = MODOS_SUPABASE.get(gamemode_id, gamemode_id)
    if not miembro:
        return ""
    roles_viejos = [r for r in miembro.roles if rol_es_tier_de_modalidad(r.name, gamemode_id)]
    if not roles_viejos:
        return f"ℹ️ No tenía rol de tier en **{nombre_modo}**."
    try:
        await miembro.remove_roles(*roles_viejos, reason=f"Tier eliminado en {nombre_modo}")
        quitados = ", ".join(r.mention for r in roles_viejos)
        return f"🏅 Rol retirado en **{nombre_modo}**: {quitados}."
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


def formatear_nombre_tier(codigo: str | None) -> str:
    if not codigo:
        return "Unranked"
    c = codigo.strip().upper()
    if len(c) == 3 and c[0] in ("H", "M", "L") and c[1] == "T" and c[2].isdigit():
        prefijo = {"H": "High", "M": "Mid", "L": "Low"}[c[0]]
        return f"{prefijo} Tier {c[2]}"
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
                crudo = msg.content.replace("```json", "").replace("```", "").strip()
                cargado = json.loads(crudo)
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

        colas_guardadas = {}
        for wl_id, est in list(waitlists_abiertas.items()):
            if guild.get_channel(wl_id):
                colas_guardadas[str(wl_id)] = {
                    "q": est["queue"],
                    "tc": est["tester_channel_id"],
                    "pm": est.get("ping_msg_id"),
                }
        db_data["active_queues"] = colas_guardadas

        cuerpo_json = json.dumps(db_data, ensure_ascii=False, separators=(",", ":"))
        payload = f"```json\n{cuerpo_json}\n```"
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
            wl_id = int(wl_id_str)
            tc_id = int(info.get("tc", 0))
        except (ValueError, TypeError):
            db_data["active_queues"].pop(wl_id_str, None)
            cambio_db = True
            continue

        wl_ch = guild.get_channel(wl_id)
        t_ch = guild.get_channel(tc_id)
        if wl_ch and t_ch:
            cola_valida = [uid for uid in info.get("q", []) if guild.get_member(uid)]
            waitlists_abiertas[wl_id] = {
                "queue": cola_valida,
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
                    waitlists_abiertas[wl_id] = {
                        "queue": [],
                        "tester_channel_id": ch.id,
                        "ping_msg_id": None,
                    }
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
        if ch.name.startswith("ht3-"):
            if parsear_topic(ch.topic).get("uid") == str(user_id):
                return ch
    return None


async def enviar_log(guild: discord.Guild, titulo: str, descripcion: str, color=COLOR_BLURPLE):
    canal_logs = buscar_canal_por_nombre(guild, "logs-tests")
    if not canal_logs:
        return
    try:
        embed = discord.Embed(
            title=titulo, description=descripcion, color=color, timestamp=datetime.now(timezone.utc)
        )
        await canal_logs.send(embed=embed)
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
                uuid_mc = data.get("id")
                nick_oficial = data.get("name")
                if uuid_mc and nick_oficial:
                    return uuid_mc.replace("-", "").lower(), nick_oficial
    except Exception as e:
        print(f"⚠️ Error consultando Mojang por nick ({nick}): {e}")
    return None, None


async def consultar_mojang_por_uuid(session: aiohttp.ClientSession, mc_uuid: str):
    uuid_limpio = mc_uuid.replace("-", "").lower()
    urls = [
        f"https://sessionserver.mojang.com/session/minecraft/profile/{uuid_limpio}",
        f"https://api.minecraftservices.com/minecraft/profile/lookup/{uuid_limpio}",
    ]
    for url in urls:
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
    h = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
    }
    if prefer:
        h["Prefer"] = prefer
    return h


def escapar_ilike(texto: str) -> str:
    return texto.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def obtener_registro_supabase(
    user_id: int, refrescar_mojang: bool = False, timeout_seg: float = 12.0
):
    if not SUPABASE_URL or not SUPABASE_KEY:
        return None
    timeout = aiohttp.ClientTimeout(total=timeout_seg)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                f"{SUPABASE_URL}/rest/v1/discord_profiles"
                f"?discord_id=eq.{user_id}&select=discord_id,username,region,mc_uuid,is_premium",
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
        nick_esc = quote(escapar_ilike(nick), safe="")
        async with session.get(
            f"{SUPABASE_URL}/rest/v1/players?username=ilike.{nick_esc}&select=id,username,region,discord_id,mc_uuid,is_premium",
            headers=headers_supabase(),
        ) as resp:
            if resp.status == 200:
                filas = await resp.json()
                if filas:
                    por_nick = filas[0]

    return por_discord, por_uuid, por_nick


async def aplicar_cambio_nick_uuid(
    session: aiohttp.ClientSession, mc_uuid: str, nick_viejo: str, nick_nuevo: str
) -> bool:
    headers_rep = headers_supabase(prefer="return=representation")
    ahora_iso = datetime.now(timezone.utc).isoformat()
    ok_algo = False

    async with session.patch(
        f"{SUPABASE_URL}/rest/v1/players?mc_uuid=eq.{quote(mc_uuid, safe='')}",
        headers=headers_rep,
        json={"username": nick_nuevo},
    ) as resp:
        if resp.status in (200, 201, 204):
            ok_algo = True

    async with session.patch(
        f"{SUPABASE_URL}/rest/v1/discord_profiles?mc_uuid=eq.{quote(mc_uuid, safe='')}",
        headers=headers_rep,
        json={"username": nick_nuevo, "updated_at": ahora_iso},
    ) as resp:
        if resp.status in (200, 201, 204):
            ok_algo = True

    return ok_algo


async def sincronizar_nicks_premium(guild_log: discord.Guild = None):
    if not SUPABASE_URL or not SUPABASE_KEY:
        return 0, [], "Falta configurar SUPABASE_KEY."

    timeout = aiohttp.ClientTimeout(total=120)
    mapa_uuids = {}
    cambios = []

    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for tabla in ("discord_profiles", "players"):
                async with session.get(
                    f"{SUPABASE_URL}/rest/v1/{tabla}?is_premium=eq.true&mc_uuid=not.is.null&select=username,mc_uuid,discord_id",
                    headers=headers_supabase(),
                ) as resp:
                    if resp.status == 200:
                        for f in await resp.json():
                            u = f.get("mc_uuid")
                            if u and u not in mapa_uuids:
                                mapa_uuids[u] = {
                                    "username": f.get("username", ""),
                                    "discord_id": f.get("discord_id"),
                                }

            revisados = 0
            for mc_uuid, info in mapa_uuids.items():
                nick_guardado = info["username"]
                nick_actual, limitado = await consultar_mojang_por_uuid(session, mc_uuid)
                revisados += 1
                if limitado:
                    break
                if nick_actual and nick_actual != nick_guardado:
                    if await aplicar_cambio_nick_uuid(session, mc_uuid, nick_guardado, nick_actual):
                        cambios.append((nick_guardado, nick_actual, info.get("discord_id")))
                await asyncio.sleep(0.6)

        if cambios:
            destinos = [guild_log] if guild_log else list(bot.guilds)
            texto = "\n".join(
                f"• `{v}` → **`{n}`**" + (f" (<@{d}>)" if d else "") for v, n, d in cambios
            )
            for g in destinos:
                if g:
                    await enviar_log(
                        g,
                        "💎 Sincronización Automática de Nicks Premium",
                        f"Se actualizaron **{len(cambios)}** nick(s) en la página web desde Mojang:\n\n{texto}",
                        color=discord.Color.teal(),
                    )
        return revisados, cambios, None
    except Exception as e:
        return 0, cambios, str(e)


async def registrar_o_actualizar_perfil(user_id: int, nick: str, region: str):
    if not SUPABASE_URL or not SUPABASE_KEY:
        return False, "⚠️ El bot no tiene configurado `SUPABASE_KEY` en Render.", False, nick, None

    discord_str = str(user_id)
    headers_rep = headers_supabase(prefer="return=representation")
    headers_upsert = headers_supabase(prefer="resolution=merge-duplicates,return=representation")
    timeout = aiohttp.ClientTimeout(total=15)

    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                f"{SUPABASE_URL}/rest/v1/discord_profiles"
                f"?discord_id=eq.{discord_str}&select=username,region,mc_uuid,is_premium",
                headers=headers_supabase(),
            ) as resp:
                if resp.status == 200:
                    propios = await resp.json()
                    if propios:
                        p = propios[0]
                        nick_act = p.get("username", nick)
                        region_act = p.get("region", region)
                        es_prem_act = bool(p.get("is_premium"))
                        detalle_tipo = (
                            "Tu cuenta **Premium** ya está vinculada permanentemente.\nSi cambias de nick en Minecraft, se actualizará sola en la web."
                            if es_prem_act
                            else "Tu cuenta **No-Premium** ya quedó registrada de forma permanente.\nNo puedes volver a rellenar el formulario para cambiarla."
                        )
                        return (
                            False,
                            f"🔒 Ya tienes un registro activo como **`{nick_act}`** (`{region_act}`).\n"
                            f"{detalle_tipo}\n*(Si cometiste un error al escribir tu nick, contacta al Staff para revisión).*",
                            es_prem_act,
                            nick_act,
                            p.get("mc_uuid"),
                        )

            mc_uuid, nick_oficial = await consultar_mojang_por_nick(session, nick)
            es_premium = bool(mc_uuid)
            if es_premium:
                nick = nick_oficial
                async with session.get(
                    f"{SUPABASE_URL}/rest/v1/discord_profiles"
                    f"?mc_uuid=eq.{quote(mc_uuid, safe='')}&select=discord_id,username",
                    headers=headers_supabase(),
                ) as resp:
                    if resp.status == 200:
                        for f in await resp.json():
                            if f.get("discord_id") != discord_str:
                                return (
                                    False,
                                    f"❌ La cuenta Premium **`{nick}`** ya está vinculada a otro usuario (<@{f['discord_id']}>).",
                                    False, nick, None,
                                )

            nick_esc = quote(escapar_ilike(nick), safe="")
            async with session.get(
                f"{SUPABASE_URL}/rest/v1/discord_profiles"
                f"?username=ilike.{nick_esc}&select=discord_id,username",
                headers=headers_supabase(),
            ) as resp:
                if resp.status != 200:
                    return False, f"⚠️ Error consultando registros ({resp.status}): `{(await resp.text())[:180]}`", False, nick, None
                for fila in await resp.json():
                    if fila.get("discord_id") != discord_str:
                        return (
                            False,
                            f"❌ El nick **`{nick}`** ya está registrado por otro usuario (<@{fila['discord_id']}>).",
                            False, nick, None,
                        )

            por_discord, por_uuid, por_nick = await buscar_jugador_supabase(
                session, user_id, nick, mc_uuid=mc_uuid
            )
            if por_uuid and por_uuid.get("discord_id") and por_uuid.get("discord_id") != discord_str:
                return (
                    False,
                    f"❌ La cuenta Premium **`{nick}`** ya pertenece a otro perfil en la web (<@{por_uuid['discord_id']}>).",
                    False, nick, None,
                )
            if por_nick:
                dueno = por_nick.get("discord_id")
                if dueno and dueno != discord_str:
                    return (
                        False,
                        f"❌ El nick **`{nick}`** ya pertenece a otro perfil en la web (<@{dueno}>).",
                        False, nick, None,
                    )
                if por_discord and por_nick["id"] != por_discord["id"] and not dueno:
                    return (
                        False,
                        f"⚠️ Ya existe un perfil antiguo en la web con el nick `{nick}` sin Discord vinculado. Pide a un Admin que lo limpie.",
                        False, nick, None,
                    )

            ahora_iso = datetime.now(timezone.utc).isoformat()
            async with session.post(
                f"{SUPABASE_URL}/rest/v1/discord_profiles?on_conflict=discord_id",
                headers=headers_upsert,
                json={
                    "discord_id": discord_str,
                    "username": nick,
                    "region": region,
                    "mc_uuid": mc_uuid,
                    "is_premium": es_premium,
                    "updated_at": ahora_iso,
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
                    json={
                        "username": nick,
                        "region": region,
                        "discord_id": discord_str,
                        "mc_uuid": mc_uuid,
                        "is_premium": es_premium,
                    },
                ) as resp:
                    if resp.status in (200, 201, 204):
                        nota_web = (
                            f"\n• **Web:** perfil actualizado de `{nick_viejo}` a `{nick}`."
                            if (nick_viejo and nick_viejo.lower() != nick.lower())
                            else "\n• **Web:** perfil sincronizado."
                        )

        tipo_txt = (
            "Premium *(permanente • Auto-Sync activo)*"
            if es_premium
            else "No-Premium *(registro único y permanente)*"
        )
        return (
            True,
            f"• **Username:** `{nick}`\n• **Región:** `{region}`\n• **Cuenta:** {tipo_txt}{nota_web}",
            es_premium, nick, mc_uuid,
        )
    except Exception as e:
        return False, f"⚠️ Error de conexión con Supabase: `{e}`", False, nick, None


async def obtener_tier_previo_supabase(user_id: int, nick: str, gamemode_id: str, mc_uuid: str = None):
    if not SUPABASE_URL or not SUPABASE_KEY:
        return None
    timeout = aiohttp.ClientTimeout(total=10)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            por_discord, por_uuid, por_nick = await buscar_jugador_supabase(
                session, user_id, nick, mc_uuid=mc_uuid
            )
            jugador = por_discord or por_uuid
            if not jugador and por_nick and (
                not por_nick.get("discord_id") or por_nick.get("discord_id") == str(user_id)
            ):
                jugador = por_nick
            if not jugador:
                return None

            async with session.get(
                f"{SUPABASE_URL}/rest/v1/player_tiers"
                f"?player_id=eq.{jugador['id']}&gamemode_id=eq.{quote(gamemode_id, safe='')}&select=tier_code",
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
    user_id: int,
    nick: str,
    region: str,
    gamemode_id: str,
    tier_code: str,
    mc_uuid: str = None,
    is_premium: bool = False,
):
    if not SUPABASE_URL or not SUPABASE_KEY:
        return False, "⚠️ Falta configurar `SUPABASE_KEY` en Render (no se actualizó la web)."

    discord_str = str(user_id)
    headers_rep = headers_supabase(prefer="return=representation")
    headers_upsert = headers_supabase(prefer="resolution=merge-duplicates,return=representation")
    timeout = aiohttp.ClientTimeout(total=15)

    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            por_discord, por_uuid, por_nick = await buscar_jugador_supabase(
                session, user_id, nick, mc_uuid=mc_uuid
            )
            nota_cambio = ""

            if por_uuid and por_uuid.get("discord_id") and por_uuid.get("discord_id") != discord_str:
                return False, f"⚠️ Esa cuenta Premium ya pertenece a otro usuario (<@{por_uuid['discord_id']}>)."

            existente = por_discord or por_uuid
            if existente:
                if por_nick and por_nick["id"] != existente["id"]:
                    dueno = por_nick.get("discord_id")
                    if dueno:
                        return False, f"⚠️ El nick `{nick}` ya pertenece a otro usuario (<@{dueno}>)."
                    return False, f"⚠️ Ya existe un registro antiguo con el nick `{nick}` sin Discord vinculado."

                player_id = existente["id"]
                nick_anterior = existente.get("username", "")
                async with session.patch(
                    f"{SUPABASE_URL}/rest/v1/players?id=eq.{player_id}",
                    headers=headers_rep,
                    json={
                        "username": nick,
                        "region": region,
                        "discord_id": discord_str,
                        "mc_uuid": mc_uuid,
                        "is_premium": is_premium,
                    },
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
                    json={
                        "username": nick,
                        "region": region,
                        "discord_id": discord_str,
                        "mc_uuid": mc_uuid,
                        "is_premium": is_premium,
                    },
                ) as resp:
                    if resp.status not in (200, 201, 204):
                        return False, f"⚠️ Error al vincular jugador ({resp.status}): `{(await resp.text())[:180]}`"
            else:
                async with session.post(
                    f"{SUPABASE_URL}/rest/v1/players",
                    headers=headers_rep,
                    json={
                        "username": nick,
                        "region": region,
                        "discord_id": discord_str,
                        "mc_uuid": mc_uuid,
                        "is_premium": is_premium,
                    },
                ) as resp:
                    if resp.status not in (200, 201):
                        return False, f"⚠️ Error al crear jugador ({resp.status}): `{(await resp.text())[:180]}`"
                    filas = await resp.json()
                    if not filas:
                        return False, "⚠️ Supabase no devolvió el ID del jugador."
                    player_id = filas[0]["id"]

            ahora_iso = datetime.now(timezone.utc).isoformat()
            async with session.post(
                f"{SUPABASE_URL}/rest/v1/player_tiers?on_conflict=player_id,gamemode_id",
                headers=headers_upsert,
                json={
                    "player_id": player_id,
                    "gamemode_id": gamemode_id,
                    "tier_code": tier_code,
                    "is_retired": False,
                    "tested_at": ahora_iso,
                },
            ) as resp:
                if resp.status not in (200, 201):
                    return False, f"⚠️ Error Supabase (player_tiers {resp.status}): `{(await resp.text())[:180]}`"

        nombre_modo = MODOS_SUPABASE.get(gamemode_id, gamemode_id)
        return True, f"🌐 Web actualizada: `{nick}` → **`{tier_code}`** en **{nombre_modo}**{nota_cambio}."
    except Exception as e:
        return False, f"⚠️ Error de conexión con Supabase: `{e}`"


async def actualizar_retiro_supabase(
    user_id: int, gamemode_id: str, retirado: bool, nick: str = None, mc_uuid: str = None
):
    if not SUPABASE_URL or not SUPABASE_KEY:
        return False, "⚠️ Falta configurar `SUPABASE_KEY` en Render."

    timeout = aiohttp.ClientTimeout(total=15)
    headers_rep = headers_supabase(prefer="return=representation")
    nombre_modo = MODOS_SUPABASE.get(gamemode_id, gamemode_id)

    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            por_discord, por_uuid, por_nick = await buscar_jugador_supabase(
                session, user_id=user_id, nick=nick, mc_uuid=mc_uuid
            )
            jugador = por_discord or por_uuid or por_nick
            if not jugador:
                return False, "⚠️ No encontré a este jugador en la base de datos de la web."

            async with session.patch(
                f"{SUPABASE_URL}/rest/v1/player_tiers"
                f"?player_id=eq.{jugador['id']}&gamemode_id=eq.{quote(gamemode_id, safe='')}",
                headers=headers_rep,
                json={"is_retired": retirado},
            ) as resp:
                if resp.status not in (200, 201):
                    return False, f"⚠️ Error en Supabase ({resp.status}): `{(await resp.text())[:180]}`"
                filas = await resp.json()
                if not filas:
                    return False, f"ℹ️ `{jugador['username']}` no tiene un tier guardado en **{nombre_modo}**."

                tier_code = filas[0].get("tier_code", "")
                estado_txt = "**Retirado**" if retirado else "**Activo**"
                return True, f"🌐 `{jugador['username']}` (`{tier_code}` en **{nombre_modo}**) pasó a estado {estado_txt}."
    except Exception as e:
        return False, f"⚠️ Error de conexión con Supabase: `{e}`"


async def eliminar_tier_supabase(
    user_id: int, gamemode_id: str, nick: str = None, mc_uuid: str = None
):
    if not SUPABASE_URL or not SUPABASE_KEY:
        return False, "⚠️ Falta configurar `SUPABASE_KEY` en Render."

    timeout = aiohttp.ClientTimeout(total=15)
    headers_rep = headers_supabase(prefer="return=representation")
    nombre_modo = MODOS_SUPABASE.get(gamemode_id, gamemode_id)

    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            por_discord, por_uuid, por_nick = await buscar_jugador_supabase(
                session, user_id=user_id, nick=nick, mc_uuid=mc_uuid
            )
            jugador = por_discord or por_uuid or por_nick
            if not jugador:
                return False, "⚠️ No encontré a este jugador en la base de datos de la web."

            async with session.delete(
                f"{SUPABASE_URL}/rest/v1/player_tiers"
                f"?player_id=eq.{jugador['id']}&gamemode_id=eq.{quote(gamemode_id, safe='')}",
                headers=headers_rep,
            ) as resp:
                if resp.status not in (200, 201, 204):
                    return False, f"⚠️ Error eliminando en Supabase ({resp.status}): `{(await resp.text())[:180]}`"
                filas = await resp.json() if resp.status != 204 else []
                if not filas:
                    return False, f"ℹ️ `{jugador['username']}` no tenía un tier registrado en **{nombre_modo}**."
                tier_code = filas[0].get("tier_code", "")
                return True, f"🗑️ Tier `{tier_code}` en **{nombre_modo}** eliminado de la web para `{jugador['username']}`."
    except Exception as e:
        return False, f"⚠️ Error de conexión con Supabase: `{e}`"


async def obtener_perfil_completo_supabase(user_id: int = None, nick_busqueda: str = None):
    if not SUPABASE_URL or not SUPABASE_KEY:
        return None
    timeout = aiohttp.ClientTimeout(total=15)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            perfil_disc = None
            if user_id is not None:
                async with session.get(
                    f"{SUPABASE_URL}/rest/v1/discord_profiles"
                    f"?discord_id=eq.{user_id}&select=discord_id,username,region,mc_uuid,is_premium",
                    headers=headers_supabase(),
                ) as resp:
                    if resp.status == 200:
                        filas = await resp.json()
                        if filas:
                            perfil_disc = filas[0]

            nick_ref = perfil_disc["username"] if perfil_disc else nick_busqueda
            uuid_ref = perfil_disc.get("mc_uuid") if perfil_disc else None

            por_discord, por_uuid, por_nick = await buscar_jugador_supabase(
                session, user_id=user_id, nick=nick_ref, mc_uuid=uuid_ref
            )
            jugador = por_discord or por_uuid or por_nick
            if not jugador and not perfil_disc:
                return None

            tiers_res = []
            if jugador:
                async with session.get(
                    f"{SUPABASE_URL}/rest/v1/player_tiers"
                    f"?player_id=eq.{jugador['id']}&select=gamemode_id,tier_code,is_retired,tested_at",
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
            "• **Región:** debe ser la región del servidor en la que deseas ser testeado (`SA`, `NA`, `EU`).\n\n"
            "• **Username:** debe ser el nick exacto de la cuenta de Minecraft con la que harás el test.\n\n"
            "⚠️ **REGISTRO ÚNICO Y PERMANENTE:** una vez enviado el formulario, **NO podrás volver a registrarte** "
            "(aplica tanto para cuentas **Premium** como **No-Premium**). Escribe tu nick exacto.\n\n"
            "🛑 **Proporcionar información falsa resultará en un test denegado.**"
        ),
        color=COLOR_CARMESI,
    )


def embed_panel_ht3() -> discord.Embed:
    return discord.Embed(
        title="👑 Solicitud de Test — HT3 o Superior",
        description=(
            "\u200b\n"
            "Canal exclusivo para jugadores que ya cuentan con **cualquier rol MT3 o superior** "
            "(`MT3`, `HT3`, `LT2`, `MT2`, `HT2`, `LT1`, `MT1` o `HT1`) en alguna modalidad.\n\n"
            "• **Requisitos:** tener al menos un rol **MT3+** y cuenta verificada en `#registro`.\n"
            "• **Proceso:** pulsa el botón y selecciona en el menú la modalidad donde tienes **MT3+** para abrir tu sala privada.\n"
            "⚠️ **ADVERTENCIA (1 SOLA MODALIDAD):** solo puedes escoger un **High Test HT3+** de **una sola modalidad**. "
            "Al abrirse tu sala se activará un **cooldown de 1 semana** y **NO podrás pedir test HT3+ de ninguna otra modalidad** hasta cumplirlo.\n"
            "• **Publicación:** al finalizar el test, el resultado se publica automáticamente en **High Results** y se refleja en la web."
        ),
        color=discord.Color.gold(),
    )


def embed_waitlist_cerrada(
    modo_display: str, rol_tester: discord.Role | None, limite: int = LIMITE_COLA_DEFAULT
) -> discord.Embed:
    mencion = rol_tester.mention if rol_tester else "`Sin rol asignado`"
    return discord.Embed(
        title=f"📝 Evaluation Waitlist — {modo_display}",
        description=(
            "\u200b\n"
            "La cola de evaluación se encuentra **cerrada** en este momento.\n"
            "Espera a que un tester disponible abra la waitlist para poder unirte.\n\n"
            f"• **Testers:** {mencion}\n\n"
            f"• **Capacidad máxima:** `{limite}`\n\n"
            "• **Estado:** Cerrada\n\n"
            "🛑 **Debes tener tu cuenta verificada en el canal de registro para participar.**"
        ),
        color=COLOR_CARMESI,
    )


def embed_waitlist_abierta(
    modo_display: str,
    rol_tester: discord.Role | None,
    cola: list[int],
    limite: int = LIMITE_COLA_DEFAULT,
) -> discord.Embed:
    mencion = rol_tester.mention if rol_tester else "`Sin rol asignado`"
    lista = (
        "\n".join(f"`{i + 1}.` <@{uid}>" for i, uid in enumerate(cola))
        if cola
        else "*Cola vacía — pulsa **Unirse a la Waitlist** para entrar.*"
    )
    return discord.Embed(
        title=f"📝 Evaluation Waitlist — {modo_display}",
        description=(
            "\u200b\n"
            "La cola de evaluación está **abierta**.\n"
            "Al unirte, serás llamado a un canal privado 1 a 1 cuando sea tu turno.\n\n"
            f"• **Testers:** {mencion}\n\n"
            f"• **En cola:** `{len(cola)}/{limite}`\n\n"
            f"{lista}"
        ),
        color=COLOR_ACTIVO,
    )


def embed_panel_testers(
    modo_display: str, cola: list[int], limite: int = LIMITE_COLA_DEFAULT
) -> discord.Embed:
    lista = (
        "\n".join(f"`{i + 1}.` <@{uid}>" for i, uid in enumerate(cola))
        if cola
        else "*No hay jugadores esperando en la cola.*"
    )
    return discord.Embed(
        title=f"⚔️ Panel de Testers — {modo_display}",
        description=(
            "\u200b\n"
            "Pulsa **Atender Siguiente** para abrir un canal privado 1 a 1 con el próximo jugador.\n\n"
            f"• **En espera:** `{len(cola)}/{limite}`\n\n"
            f"{lista}"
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
                    await msg.edit(
                        embed=embed_panel_testers(modo_display, estado["queue"], limite),
                        view=TesterQueueView(),
                    )
                    break


def obtener_datos_test(channel: discord.TextChannel):
    if channel.id in tests_activos:
        return tests_activos[channel.id]
    topic_data = parsear_topic(channel.topic)
    if "uid" in topic_data and "tid" in topic_data and "mode" in topic_data:
        info = {
            "user_id": int(topic_data["uid"]),
            "tester_id": int(topic_data["tid"]),
            "mode": topic_data["mode"],
            "nick": topic_data.get("nick", ""),
            "region": topic_data.get("region", ""),
        }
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
    for ch in guild.text_channels:
        if ch.name.startswith("test-") and parsear_topic(ch.topic).get("tid") == str(tester_id):
            return ch
    return None


def jugador_tiene_test_activo(guild: discord.Guild, user_id: int) -> discord.TextChannel | None:
    for cid, info in list(tests_activos.items()):
        ch = guild.get_channel(cid)
        if not ch:
            tests_activos.pop(cid, None)
            continue
        if info["user_id"] == user_id:
            return ch
    for ch in guild.text_channels:
        if ch.name.startswith("test-") and parsear_topic(ch.topic).get("uid") == str(user_id):
            return ch
    return None


# ==========================================
# MODALES (REGISTRO, TIER NORMAL Y TIER HT3+)
# ==========================================
class RegistroModal(discord.ui.Modal, title="Verificar Cuenta (Registro Único)"):
    aviso_input = discord.ui.TextInput(
        label="⚠️ No podrás volver a registrarte (Prem/No-Prem)",
        default="CONFIRMO QUE ES MI NICK DEFINITIVO",
        required=True,
        min_length=1,
        max_length=60,
    )
    nick_input = discord.ui.TextInput(
        label="Username exacto de Minecraft (sin espacios)",
        placeholder="Ej: Notch",
        min_length=2,
        max_length=20,
        required=True,
    )
    region_input = discord.ui.TextInput(
        label="Región (SA, NA, EU, AS, OC)",
        placeholder="Ej: SA",
        min_length=2,
        max_length=10,
        required=True,
    )

    async def on_submit(self, interaction: discord.Interaction):
        nick = self.nick_input.value.strip()
        region = self.region_input.value.strip().upper()
        if " " in nick:
            return await interaction.response.send_message(
                "❌ El username de Minecraft no puede llevar espacios.", ephemeral=True
            )

        await interaction.response.defer(ephemeral=True)
        ok, mensaje, es_premium, nick_final, mc_uuid = await registrar_o_actualizar_perfil(
            interaction.user.id, nick, region
        )
        if ok:
            avatar_ref = mc_uuid if (es_premium and mc_uuid) else nick_final
            embed = discord.Embed(
                title="Cuenta Verificada (Registro Permanente)",
                description=f"\u200b\n{mensaje}",
                color=COLOR_ACTIVO,
            )
            embed.set_thumbnail(url=f"https://mc-heads.net/avatar/{quote(avatar_ref, safe='')}/128")
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.followup.send(mensaje, ephemeral=True)


class EntregarTierModal(discord.ui.Modal, title="Entregar Tier"):
    tier_input = discord.ui.TextInput(
        label="Tier obtenido (LT5 hasta LT3; HT3+ Admin)",
        placeholder="Ej: LT5, MT4, HT4, LT3...",
        min_length=3,
        max_length=4,
        required=True,
    )
    prev_input = discord.ui.TextInput(
        label="Previous Rank (opcional, vacío = automático)",
        placeholder="Déjalo vacío para leerlo de la web",
        required=False,
        max_length=10,
    )

    def __init__(self, user_id: int, tester_id: int, gamemode_id: str, nick: str, region: str):
        super().__init__()
        self.user_id = user_id
        self.tester_id = tester_id
        self.gamemode_id = gamemode_id
        self.nick = nick
        self.region = region

    async def on_submit(self, interaction: discord.Interaction):
        tier_nuevo = self.tier_input.value.strip().upper()
        tier_ant_manual = self.prev_input.value.strip().upper()

        if tier_nuevo not in TIERS_VALIDOS:
            return await interaction.response.send_message(
                f"❌ Tier inválido (`{tier_nuevo}`). Usa uno entre **HT1** y **LT5**.", ephemeral=True
            )
        if tier_nuevo in HIGH_TIERS and not es_staff(interaction.user):
            return await interaction.response.send_message(
                "❌ Los tiers **HT3 o superiores** se evalúan en la sala de **High Test HT3+**.", ephemeral=True
            )

        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        gamemode_id = self.gamemode_id
        nombre_modo = MODOS_SUPABASE.get(gamemode_id, gamemode_id)

        perfil = await obtener_registro_supabase(self.user_id, refrescar_mojang=True)
        nick = perfil["username"] if perfil else self.nick
        region = perfil["region"] if perfil else self.region
        mc_uuid = perfil.get("mc_uuid") if perfil else None
        is_premium = bool(perfil.get("is_premium")) if perfil else False

        if not nick or not region:
            ch_reg = buscar_canal_por_nombre(guild, "registro")
            return await interaction.followup.send(
                f"⚠️ <@{self.user_id}> no tiene su cuenta verificada. Pídele que se registre en {ch_reg.mention if ch_reg else '`#registro`'}.",
                ephemeral=True,
            )

        if tier_ant_manual:
            prev_rank_legible = formatear_nombre_tier(tier_ant_manual)
        else:
            prev_code = await obtener_tier_previo_supabase(self.user_id, nick, gamemode_id, mc_uuid=mc_uuid)
            prev_rank_legible = formatear_nombre_tier(prev_code)

        rank_earned_legible = formatear_nombre_tier(tier_nuevo)
        web_ok, msg_web = await guardar_tier_supabase(
            user_id=self.user_id, nick=nick, region=region, gamemode_id=gamemode_id,
            tier_code=tier_nuevo, mc_uuid=mc_uuid, is_premium=is_premium,
        )

        es_high = tier_nuevo in HIGH_TIERS
        if es_high:
            canal_res = buscar_canal_high_results(guild)
            titulo_embed = f"{nick}'s High Test Results 👑"
            color_embed = discord.Color.gold()
        else:
            canal_res = buscar_canal_por_nombre(guild, "results", excluir="high")
            titulo_embed = f"{nick}'s Test Results 🏆"
            color_embed = COLOR_BLURPLE

        if not canal_res:
            msg_discord = f"⚠️ No encontré el canal {'`#high-results`' if es_high else '`#results`'} en el servidor."
        else:
            avatar_ref = mc_uuid if (is_premium and mc_uuid) else nick
            embed_res = discord.Embed(
                title=titulo_embed, color=color_embed, timestamp=datetime.now(timezone.utc)
            )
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
            guild,
            f"🏆 Test Finalizado — {nombre_modo}",
            (
                f"**Jugador:** <@{self.user_id}> (`{nick}` | `{region}` | {'Premium' if is_premium else 'No-Premium'})\n"
                f"**Tester:** <@{self.tester_id}>\n"
                f"**Previous Rank:** {prev_rank_legible}\n"
                f"**Rank Earned:** **{rank_earned_legible}** (`{tier_nuevo}`)\n"
                f"**Web:** {'Actualizada' if web_ok else 'Con advertencia'}"
            ),
            color=COLOR_ACTIVO,
        )

        await interaction.followup.send("\n".join(x for x in (msg_discord, msg_web, msg_rol) if x), ephemeral=True)
        canal_test = interaction.channel
        tests_activos.pop(canal_test.id, None)
        try:
            await canal_test.send(
                f"✅ Test completado para <@{self.user_id}> (**{tier_nuevo}** en **{nombre_modo}**). "
                "Este canal se cerrará en 10 segundos."
            )
            await asyncio.sleep(10)
            await canal_test.delete(reason="Test finalizado")
        except Exception:
            pass


class EntregarTierHT3Modal(discord.ui.Modal, title="Entregar Tier — High Test HT3+"):
    tier_input = discord.ui.TextInput(
        label="Tier obtenido (ej: MT3, HT3, LT2, MT2, HT1)",
        placeholder="Ej: HT3, LT2, MT3...",
        min_length=3,
        max_length=4,
        required=True,
    )
    prev_input = discord.ui.TextInput(
        label="Previous Rank (opcional, vacío = automático)",
        placeholder="Déjalo vacío para leerlo de la web",
        required=False,
        max_length=10,
    )

    def __init__(self, user_id: int, tester_id: int, gamemode_id: str):
        super().__init__()
        self.user_id = user_id
        self.tester_id = tester_id
        self.gamemode_id = gamemode_id

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return await interaction.response.send_message("❌ Error de servidor.", ephemeral=True)

        roles_tester = obtener_roles_tester_modalidad(guild, self.gamemode_id)
        es_tester_modo = any(r in interaction.user.roles for r in roles_tester)
        if not es_staff(interaction.user) and not es_tester_modo:
            return await interaction.response.send_message(
                "❌ Solo un Tester de esta modalidad o Staff puede entregar este tier.", ephemeral=True
            )

        tier_nuevo = self.tier_input.value.strip().upper()
        tier_ant_manual = self.prev_input.value.strip().upper()
        if tier_nuevo not in TIERS_VALIDOS:
            return await interaction.response.send_message(
                f"❌ Tier inválido (`{tier_nuevo}`). Usa uno entre **HT1** y **LT5** (ej: `MT3`, `HT3`, `LT2`).",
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

        nick = perfil["username"]
        region = perfil["region"]
        mc_uuid = perfil.get("mc_uuid")
        is_premium = bool(perfil.get("is_premium"))

        if tier_ant_manual:
            prev_rank_legible = formatear_nombre_tier(tier_ant_manual)
        else:
            prev_code = await obtener_tier_previo_supabase(self.user_id, nick, gamemode_id, mc_uuid=mc_uuid)
            prev_rank_legible = formatear_nombre_tier(prev_code)

        rank_earned_legible = formatear_nombre_tier(tier_nuevo)
        web_ok, msg_web = await guardar_tier_supabase(
            user_id=self.user_id, nick=nick, region=region, gamemode_id=gamemode_id,
            tier_code=tier_nuevo, mc_uuid=mc_uuid, is_premium=is_premium,
        )

        canal_high = buscar_canal_high_results(guild)
        if not canal_high:
            msg_discord = "⚠️ No encontré un canal `#high-results` en el servidor."
        else:
            avatar_ref = mc_uuid if (is_premium and mc_uuid) else nick
            embed_res = discord.Embed(
                title=f"{nick}'s High Test Results 👑",
                color=discord.Color.gold(),
                timestamp=datetime.now(timezone.utc),
            )
            embed_res.set_thumbnail(url=f"https://mc-heads.net/avatar/{quote(avatar_ref, safe='')}/128")
            embed_res.add_field(name="Tester:", value=f"<@{self.tester_id}>", inline=False)
            embed_res.add_field(name="Region:", value=region, inline=False)
            embed_res.add_field(name="Username:", value=nick, inline=False)
            embed_res.add_field(name="Gamemode:", value=nombre_modo, inline=False)
            embed_res.add_field(name="Previous Rank:", value=prev_rank_legible, inline=False)
            embed_res.add_field(name="Rank Earned:", value=rank_earned_legible, inline=False)
            try:
                msg_pub = await canal_high.send(content=f"<@{self.user_id}>", embed=embed_res)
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
            guild,
            f"👑 High Test HT3+ Finalizado — {nombre_modo}",
            (
                f"**Jugador:** <@{self.user_id}> (`{nick}` | `{region}` | {'Premium' if is_premium else 'No-Premium'})\n"
                f"**Tester:** <@{self.tester_id}>\n"
                f"**Previous Rank:** {prev_rank_legible}\n"
                f"**Rank Earned:** **{rank_earned_legible}** (`{tier_nuevo}`)\n"
                f"**Web:** {'Actualizada' if web_ok else 'Con advertencia'}\n"
                f"**Cooldown HT3+:** 1 semana (termina <t:{ts}:f>)"
            ),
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
# VISTAS PERSISTENTES Y MENÚ HT3+
# ==========================================
class RegistroView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Verificar Cuenta", style=discord.ButtonStyle.primary, custom_id="reg_abrir_modal")
    async def abrir_registro(self, interaction: discord.Interaction, button: discord.ui.Button):
        perfil = await obtener_registro_supabase(interaction.user.id, refrescar_mojang=False, timeout_seg=2.5)
        if perfil:
            es_prem = bool(perfil.get("is_premium"))
            extra = (
                "Si cambias de nick en Mojang, se actualizará solo en la web."
                if es_prem
                else "Las cuentas No-Premium tampoco pueden re-registrarse."
            )
            return await interaction.response.send_message(
                f"🔒 Ya tienes tu cuenta registrada como **`{perfil['username']}`** (`{perfil['region']}`).\n"
                f"{extra}\n*(Si hubo un error en tu nick, pide ayuda al Staff).*",
                ephemeral=True,
            )
        await interaction.response.send_modal(RegistroModal())

    @discord.ui.button(label="Ver Perfil", style=discord.ButtonStyle.primary, custom_id="reg_ver_perfil")
    async def ver_perfil(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        perfil = await obtener_registro_supabase(interaction.user.id, refrescar_mojang=True)
        if not perfil:
            return await interaction.followup.send(
                "ℹ️ Todavía no has verificado tu cuenta. Pulsa **Verificar Cuenta** para empezar.", ephemeral=True
            )
        nick = perfil["username"]
        region = perfil["region"]
        es_prem = bool(perfil.get("is_premium"))
        tipo = "Premium *(permanente • Auto-Sync activo)*" if es_prem else "No-Premium *(permanente)*"
        avatar_ref = perfil["mc_uuid"] if (es_prem and perfil.get("mc_uuid")) else nick
        embed = discord.Embed(
            title="Perfil de Evaluación",
            description=f"\u200b\n• **Username:** `{nick}`\n• **Región:** `{region}`\n• **Cuenta:** {tipo}",
            color=COLOR_BLURPLE,
        )
        embed.set_thumbnail(url=f"https://mc-heads.net/avatar/{quote(avatar_ref, safe='')}/128")
        await interaction.followup.send(embed=embed, ephemeral=True)


class HT3ChannelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Entregar Tier", style=discord.ButtonStyle.success, custom_id="ht3_entregar")
    async def entregar_tier(self, interaction: discord.Interaction, button: discord.ui.Button):
        topic = parsear_topic(interaction.channel.topic)
        if "uid" not in topic or not topic["uid"].isdigit():
            return await interaction.response.send_message(
                "❌ No encontré los datos de este ticket HT3+.", ephemeral=True
            )

        user_id = int(topic["uid"])
        slug_modo = topic.get("mode", "")
        roles_tester = obtener_roles_tester_modalidad(interaction.guild, slug_modo)
        es_tester_modo = any(r in interaction.user.roles for r in roles_tester)
        if not es_staff(interaction.user) and not es_tester_modo:
            return await interaction.response.send_message(
                "❌ Solo un Tester de esta modalidad o Staff puede entregar el tier.", ephemeral=True
            )

        if slug_modo not in MODOS_SUPABASE:
            return await interaction.response.send_message(
                "⚠️ No se detectó una modalidad válida para sincronizar con la web. Usa `!settier` manualmente.",
                ephemeral=True,
            )

        await interaction.response.send_modal(
            EntregarTierHT3Modal(user_id=user_id, tester_id=interaction.user.id, gamemode_id=slug_modo)
        )

    @discord.ui.button(label="Cerrar (CD 7d)", style=discord.ButtonStyle.secondary, custom_id="ht3_finalizar")
    async def finalizar(self, interaction: discord.Interaction, button: discord.ui.Button):
        topic = parsear_topic(interaction.channel.topic)
        if "uid" not in topic or not topic["uid"].isdigit():
            return await interaction.response.send_message(
                "❌ No encontré los datos de este ticket HT3+.", ephemeral=True
            )

        user_id = int(topic["uid"])
        slug_modo = topic.get("mode", "ht3")
        nombre_modo = MODOS_SUPABASE.get(slug_modo, slug_modo.upper())
        roles_tester = obtener_roles_tester_modalidad(interaction.guild, slug_modo)
        es_tester_modo = any(r in interaction.user.roles for r in roles_tester)
        if not es_staff(interaction.user) and not es_tester_modo:
            return await interaction.response.send_message(
                "❌ Solo un Tester de esta modalidad o Staff puede cerrar este ticket.", ephemeral=True
            )

        await interaction.response.defer(ephemeral=True)
        fin = await aplicar_cooldown(interaction.guild, user_id, "ht3", COOLDOWN_HT3_HORAS)
        ts = int(fin.timestamp())

        await enviar_log(
            interaction.guild,
            f"👑 Sala HT3+ Cerrada sin Resultado — {nombre_modo}",
            f"**Jugador:** <@{user_id}>\n**Cerrado por:** {interaction.user.mention}\n**Cooldown HT3+:** 1 semana (termina <t:{ts}:f>)",
            color=discord.Color.orange(),
        )
        await interaction.followup.send(
            f"✅ Cooldown de **7 días** confirmado para <@{user_id}>. Cerrando canal...", ephemeral=True
        )
        try:
            await interaction.channel.send(
                f"👑 Sala HT3+ cerrada por {interaction.user.mention} (sin publicación de resultado). "
                f"<@{user_id}> podrá volver a solicitar un test HT3+ <t:{ts}:R>. Cerrando en 5 segundos..."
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
        roles_tester = obtener_roles_tester_modalidad(interaction.guild, slug_modo)
        es_tester_modo = any(r in interaction.user.roles for r in roles_tester)
        if not es_staff(interaction.user) and not es_tester_modo:
            return await interaction.response.send_message(
                "❌ Solo un Tester de esta modalidad o Staff puede cancelar este ticket.", ephemeral=True
            )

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
            discord.SelectOption(
                label=gm_display[:100],
                value=gm_id[:100],
                description=f"Rol detectado: {rol_nombre}"[:100],
            )
            for gm_id, gm_display, rol_nombre in opciones_ht3[:25]
        ]
        super().__init__(
            placeholder="Elige la modalidad MT3+ a testear...",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return await interaction.response.send_message("❌ Error de servidor.", ephemeral=True)

        user_id = interaction.user.id
        if user_id in ht3_creando:
            return await interaction.response.edit_message(
                content="⏳ Ya se está creando tu sala HT3+. Espera un momento.", view=None
            )

        fin_cd = obtener_cooldown(user_id, "ht3")
        if fin_cd:
            ts = int(fin_cd.timestamp())
            return await interaction.response.edit_message(
                content=(
                    f"⏳ Ya solicitaste un High Test **HT3+** recientemente.\n"
                    f"Solo puedes elegir **una sola modalidad** por semana; podrás volver a solicitar otro <t:{ts}:R> (<t:{ts}:f>)."
                ),
                view=None,
            )

        canal_abierto = usuario_tiene_ht3_abierto(guild, user_id)
        if canal_abierto:
            return await interaction.response.edit_message(
                content=f"⚠️ Ya tienes una sala **HT3+** abierta en {canal_abierto.mention}.", view=None
            )

        miembro = guild.get_member(user_id)
        opciones_actuales = obtener_modalidades_ht3_plus(guild, miembro or interaction.user)
        validos_map = {gm_id: (gm_disp, r_nom) for gm_id, gm_disp, r_nom in opciones_actuales}

        elegido_id = self.values[0]
        if elegido_id not in validos_map:
            return await interaction.response.edit_message(
                content="❌ Ya no cumples con el requisito de **MT3+** en esa modalidad.", view=None
            )

        ht3_creando.add(user_id)
        try:
            await interaction.response.edit_message(
                content="⏳ Creando tu sala privada para la evaluación...", view=None
            )

            gm_display, rol_nombre = validos_map[elegido_id]
            slug_modo = elegido_id if elegido_id in MODOS_SUPABASE else "ht3"

            perfil = await obtener_registro_supabase(user_id, refrescar_mojang=True)
            nick = perfil["username"] if perfil else interaction.user.display_name
            region = perfil["region"] if perfil else "N/A"
            es_prem = bool(perfil.get("is_premium")) if perfil else False
            avatar_ref = (perfil["mc_uuid"] if (es_prem and perfil.get("mc_uuid")) else nick) if perfil else ""

            roles_tester_modo = obtener_roles_tester_modalidad(guild, slug_modo)
            roles_admins = [
                r for r in guild.roles if r.permissions.administrator or r.permissions.manage_guild
            ]
            overwrites = {
                guild.default_role: discord.PermissionOverwrite(view_channel=False),
                guild.me: discord.PermissionOverwrite(
                    view_channel=True, send_messages=True, manage_channels=True,
                    embed_links=True, read_message_history=True,
                ),
                interaction.user: discord.PermissionOverwrite(
                    view_channel=True, send_messages=True, read_message_history=True
                ),
            }
            for rol in roles_admins[:5]:
                overwrites[rol] = discord.PermissionOverwrite(
                    view_channel=True, send_messages=True, read_message_history=True
                )
            for rol in roles_tester_modo:
                overwrites[rol] = discord.PermissionOverwrite(
                    view_channel=True, send_messages=True, read_message_history=True
                )

            categoria = guild.get_channel(self.categoria_id) if self.categoria_id else interaction.channel.category
            nombre_limpio = "".join(c for c in interaction.user.name.lower() if c.isalnum())[:12] or "player"

            try:
                canal_ht3 = await guild.create_text_channel(
                    name=f"ht3-{slug_modo}-{nombre_limpio}",
                    category=categoria,
                    overwrites=overwrites,
                    topic=construir_topic({"uid": user_id, "mode": slug_modo}),
                    reason=f"Solicitud HT3+ ({gm_display}) de {interaction.user}",
                )
            except discord.Forbidden:
                return await interaction.edit_original_response(
                    content="❌ No tengo permiso de **Gestionar canales** para crear la sala HT3+."
                )

            # Activa de inmediato el cooldown global de 1 semana para bloquear cualquier otra modalidad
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
                    f"• **Rol MT3+:** `{rol_nombre}`\n"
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
                embed=embed_ticket,
                view=HT3ChannelView(),
                allowed_mentions=discord.AllowedMentions(users=True, roles=True),
            )
            await enviar_log(
                guild,
                "👑 Nueva Solicitud HT3+",
                (
                    f"**Jugador:** {interaction.user.mention} (`{nick}`)\n"
                    f"**Modalidad:** {gm_display} (`{rol_nombre}`)\n"
                    f"**Sala:** {canal_ht3.mention}\n"
                    f"**Cooldown HT3+:** termina <t:{ts_nuevo}:R>"
                ),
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
        user_id = interaction.user.id
        guild = interaction.guild

        if user_id in ht3_creando:
            return await interaction.response.send_message(
                "⏳ Ya se está procesando tu solicitud HT3+.", ephemeral=True
            )

        fin_cd = obtener_cooldown(user_id, "ht3")
        if fin_cd:
            ts = int(fin_cd.timestamp())
            return await interaction.response.send_message(
                f"⏳ Ya solicitaste un High Test **HT3+** recientemente.\n"
                f"Solo puedes hacer el test de **una sola modalidad** por semana; podrás volver a solicitar otro <t:{ts}:R> (<t:{ts}:f>).",
                ephemeral=True,
            )

        canal_abierto = usuario_tiene_ht3_abierto(guild, user_id)
        if canal_abierto:
            return await interaction.response.send_message(
                f"⚠️ Ya tienes una sala **HT3+** abierta en {canal_abierto.mention}.", ephemeral=True
            )

        miembro = guild.get_member(user_id) if guild else None
        opciones_ht3 = obtener_modalidades_ht3_plus(guild, miembro or interaction.user) if guild else []
        if not opciones_ht3:
            return await interaction.response.send_message(
                "🔒 Acceso denegado: necesitas tener al menos un rol **MT3** o superior "
                "(`MT3`, `HT3`, `LT2`, `MT2`, `HT2`, `LT1`, `MT1`, `HT1`) en alguna modalidad.",
                ephemeral=True,
            )

        categoria_id = interaction.channel.category.id if (interaction.channel and interaction.channel.category) else None
        await interaction.response.send_message(
            "⚠️ **Advertencia:** solo puedes escoger un **High Test HT3+** de **una sola modalidad**. "
            "Al crear tu sala, se aplicará un **cooldown de 1 semana** y **NO podrás hacer el test HT3+ de ninguna otra modalidad** hasta cumplirlo.\n\n"
            "👑 Selecciona la modalidad en la que tienes **MT3+** y deseas ser testeado:",
            view=SeleccionModalidadHT3View(opciones_ht3, categoria_id),
            ephemeral=True,
        )


class WaitlistView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Unirse a la Waitlist", style=discord.ButtonStyle.primary, custom_id="wl_unirse")
    async def unirse(self, interaction: discord.Interaction, button: discord.ui.Button):
        canal = interaction.channel
        guild = interaction.guild
        user = interaction.user

        motivo_ban = db_data["banned"].get(str(user.id))
        if motivo_ban is not None:
            return await interaction.response.send_message(
                f"⛔ Tienes bloqueado el acceso a las waitlists.\n• **Motivo:** {motivo_ban}", ephemeral=True
            )

        estado = waitlists_abiertas.get(canal.id)
        if estado is None:
            return await interaction.response.send_message(
                "🔒 La waitlist está cerrada en este momento.", ephemeral=True
            )

        modo_id, modo_display = detectar_modalidad(canal.name)
        if user.id in estado["queue"]:
            pos = estado["queue"].index(user.id) + 1
            return await interaction.response.send_message(
                f"ℹ️ Ya estás en la cola (posición **#{pos}**).", ephemeral=True
            )

        limite = obtener_limite_cola(canal.id)
        if len(estado["queue"]) >= limite:
            return await interaction.response.send_message(
                f"⛔ La waitlist de **{modo_display}** está llena (`{len(estado['queue'])}/{limite}`). Intenta en unos minutos.",
                ephemeral=True,
            )

        canal_activo = jugador_tiene_test_activo(guild, user.id)
        if canal_activo:
            return await interaction.response.send_message(
                f"⚠️ Ya tienes un test activo en {canal_activo.mention}.", ephemeral=True
            )

        if modo_id:
            fin_cd = obtener_cooldown(user.id, modo_id)
            if fin_cd:
                ts = int(fin_cd.timestamp())
                return await interaction.response.send_message(
                    f"⏳ Estás en cooldown para **{modo_display}**. Podrás volver a entrar <t:{ts}:R> (<t:{ts}:f>).",
                    ephemeral=True,
                )

        await interaction.response.defer(ephemeral=True)
        perfil = await obtener_registro_supabase(user.id, refrescar_mojang=True)
        if not perfil:
            ch_reg = buscar_canal_por_nombre(guild, "registro")
            return await interaction.followup.send(
                f"⚠️ Primero verifica tu cuenta en {ch_reg.mention if ch_reg else '`#registro`'} para poder entrar a una waitlist.",
                ephemeral=True,
            )

        estado_actual = waitlists_abiertas.get(canal.id)
        if estado_actual is None:
            return await interaction.followup.send("🔒 La waitlist se acaba de cerrar.", ephemeral=True)
        if user.id in estado_actual["queue"]:
            pos = estado_actual["queue"].index(user.id) + 1
            return await interaction.followup.send(f"ℹ️ Ya estás en la cola (posición **#{pos}**).", ephemeral=True)
        if len(estado_actual["queue"]) >= obtener_limite_cola(canal.id):
            return await interaction.followup.send("⛔ La waitlist se acaba de llenar.", ephemeral=True)

        estado_actual["queue"].append(user.id)
        pos = len(estado_actual["queue"])
        await interaction.followup.send(
            f"✅ Entraste a la waitlist de **{modo_display}** como **`{perfil['username']}`** (`{perfil['region']}`) — posición **#{pos}**.",
            ephemeral=True,
        )
        await actualizar_paneles_cola(guild, canal)
        await guardar_db(guild)

    @discord.ui.button(label="Salir", style=discord.ButtonStyle.danger, custom_id="wl_salir")
    async def salir(self, interaction: discord.Interaction, button: discord.ui.Button):
        canal = interaction.channel
        guild = interaction.guild
        estado = waitlists_abiertas.get(canal.id)
        if not estado or interaction.user.id not in estado["queue"]:
            return await interaction.response.send_message("ℹ️ No estás en esta waitlist.", ephemeral=True)

        estado["queue"].remove(interaction.user.id)
        await interaction.response.send_message("Saliste de la waitlist.", ephemeral=True)
        await actualizar_paneles_cola(guild, canal)
        await guardar_db(guild)

    @discord.ui.button(label="Abrir Queue", style=discord.ButtonStyle.secondary, custom_id="wl_abrir")
    async def abrir_queue(self, interaction: discord.Interaction, button: discord.ui.Button):
        canal = interaction.channel
        guild = interaction.guild
        if not es_tester_de_canal(interaction.user, canal.id):
            return await interaction.response.send_message(
                "❌ Solo los Testers de esta modalidad pueden abrir la queue.", ephemeral=True
            )

        modo_id, modo_display = detectar_modalidad(canal.name)
        if not modo_id:
            return await interaction.response.send_message(
                "❌ No detecté la modalidad en el nombre de este canal.", ephemeral=True
            )
        if canal.id in waitlists_abiertas:
            return await interaction.response.send_message("ℹ️ Esta waitlist ya está abierta.", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        rol_tester = obtener_rol_tester(guild, canal)
        rol_ping = obtener_rol_ping(guild, canal)
        limite = obtener_limite_cola(canal.id)

        nombre_ch_testers = f"testers-{modo_id}"
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            guild.me: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, manage_channels=True, embed_links=True
            ),
            interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True),
        }
        if rol_tester:
            overwrites[rol_tester] = discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True
            )

        ch_testers = discord.utils.get(guild.text_channels, name=nombre_ch_testers)
        if not ch_testers:
            try:
                ch_testers = await guild.create_text_channel(
                    name=nombre_ch_testers,
                    category=canal.category,
                    overwrites=overwrites,
                    topic=f"waitlist_id={canal.id}|mode={modo_id}",
                    reason=f"Queue abierta por {interaction.user}",
                )
            except discord.Forbidden:
                return await interaction.followup.send(
                    "❌ No tengo permiso de **Gestionar canales** para crear el canal de testers.", ephemeral=True
                )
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

        waitlists_abiertas[canal.id] = {
            "queue": [],
            "tester_channel_id": ch_testers.id,
            "ping_msg_id": ping_msg_id,
        }
        tester_a_waitlist[ch_testers.id] = canal.id

        await ch_testers.send(
            content=rol_tester.mention if rol_tester else interaction.user.mention,
            embed=embed_panel_testers(modo_display, [], limite),
            view=TesterQueueView(),
        )
        await actualizar_paneles_cola(guild, canal)
        await guardar_db(guild)
        await interaction.followup.send(
            f"✅ Queue de **{modo_display}** abierta. Panel de testers en {ch_testers.mention}.", ephemeral=True
        )

    @discord.ui.button(label="Cerrar Queue", style=discord.ButtonStyle.secondary, custom_id="wl_cerrar")
    async def cerrar_queue(self, interaction: discord.Interaction, button: discord.ui.Button):
        canal = interaction.channel
        guild = interaction.guild
        if not es_tester_de_canal(interaction.user, canal.id):
            return await interaction.response.send_message(
                "❌ Solo los Testers de esta modalidad pueden cerrar la queue.", ephemeral=True
            )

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
        guild = interaction.guild
        tester = interaction.user

        wl_id = tester_a_waitlist.get(interaction.channel.id)
        if not wl_id:
            topic = parsear_topic(interaction.channel.topic)
            if "waitlist_id" in topic:
                wl_id = int(topic["waitlist_id"])
                tester_a_waitlist[interaction.channel.id] = wl_id

        if not wl_id or wl_id not in waitlists_abiertas:
            return await interaction.response.send_message(
                "❌ Esta queue no está activa. Ábrela de nuevo desde el canal de waitlist.", ephemeral=True
            )
        if not es_tester_de_canal(tester, wl_id):
            return await interaction.response.send_message(
                "❌ No tienes permiso de Tester para esta modalidad.", ephemeral=True
            )

        test_previo = tester_tiene_test_activo(guild, tester.id)
        if test_previo:
            return await interaction.response.send_message(
                f"⚠️ Ya estás atendiendo un test en {test_previo.mention}.", ephemeral=True
            )

        estado = waitlists_abiertas[wl_id]
        if not estado["queue"]:
            return await interaction.response.send_message(
                "ℹ️ No hay jugadores esperando en la cola.", ephemeral=True
            )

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
            return await interaction.followup.send(
                "ℹ️ Los usuarios en cola ya no estaban disponibles en el servidor.", ephemeral=True
            )

        perfil = await obtener_registro_supabase(jugador.id, refrescar_mojang=True)
        nick = perfil["username"] if perfil else ""
        region = perfil["region"] if perfil else ""
        es_prem = bool(perfil.get("is_premium")) if perfil else False
        avatar_ref = (perfil["mc_uuid"] if (es_prem and perfil.get("mc_uuid")) else nick) if perfil else ""

        nombre_limpio = "".join(c for c in jugador.name.lower() if c.isalnum())[:12] or "player"
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            guild.me: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, manage_channels=True,
                embed_links=True, read_message_history=True,
            ),
            tester: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True
            ),
            jugador: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True
            ),
        }

        try:
            ch_test = await guild.create_text_channel(
                name=f"test-{modo_id}-{nombre_limpio}",
                category=wl_channel.category if wl_channel else interaction.channel.category,
                overwrites=overwrites,
                topic=construir_topic({
                    "uid": jugador.id, "tid": tester.id, "mode": modo_id,
                    "nick": nick, "region": region,
                }),
                reason=f"Test 1 a 1 ({modo_display}) entre {tester} y {jugador}",
            )
        except discord.Forbidden:
            estado["queue"].insert(0, jugador.id)
            return await interaction.followup.send(
                "❌ No tengo permiso de **Gestionar canales** para crear la sala privada.", ephemeral=True
            )

        tests_activos[ch_test.id] = {
            "user_id": jugador.id, "tester_id": tester.id, "mode": modo_id,
            "nick": nick, "region": region,
        }

        badge = "Premium" if es_prem else "No-Premium"
        datos_txt = (
            f"• **Username:** `{nick}` ({badge})\n• **Región:** `{region}`"
            if nick
            else "⚠️ *Sin registro detectado (pide al jugador verificar su cuenta en `#registro`).*"
        )
        embed_inicio = discord.Embed(
            title=f"⚔️ Evaluación — {modo_display}",
            description=(
                "\u200b\n"
                f"• **Jugador:** {jugador.mention}\n"
                f"• **Tester:** {tester.mention}\n"
                f"{datos_txt}\n\n"
                "Cuando finalice el combate, el tester usará **Entregar Tier**."
            ),
            color=COLOR_BLURPLE,
        )
        if avatar_ref:
            embed_inicio.set_thumbnail(url=f"https://mc-heads.net/avatar/{quote(avatar_ref, safe='')}/128")

        await ch_test.send(
            content=f"{tester.mention} {jugador.mention}", embed=embed_inicio, view=TestChannelView()
        )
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
            return await interaction.response.send_message(
                "❌ Solo el Tester asignado a este canal puede entregar el tier.", ephemeral=True
            )
        await interaction.response.send_modal(
            EntregarTierModal(
                user_id=info["user_id"], tester_id=info["tester_id"],
                gamemode_id=info["mode"], nick=info.get("nick", ""), region=info.get("region", ""),
            )
        )

    @discord.ui.button(label="AFK (6h)", style=discord.ButtonStyle.secondary, custom_id="test_afk")
    async def marcar_afk(self, interaction: discord.Interaction, button: discord.ui.Button):
        info = obtener_datos_test(interaction.channel)
        if not info:
            return await interaction.response.send_message("❌ No encontré información de este test.", ephemeral=True)
        if interaction.user.id != info["tester_id"] and not es_staff(interaction.user):
            return await interaction.response.send_message(
                "❌ Solo el Tester asignado puede marcar AFK.", ephemeral=True
            )

        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        nombre_modo = MODOS_SUPABASE.get(info["mode"], info["mode"])
        await aplicar_cooldown(guild, info["user_id"], info["mode"], COOLDOWN_AFK_HORAS)
        await enviar_log(
            guild,
            f"⏰ Test Cerrado por AFK — {nombre_modo}",
            f"**Jugador:** <@{info['user_id']}>\n**Tester:** <@{info['tester_id']}>\n**Cooldown aplicado:** 6 horas",
            color=discord.Color.orange(),
        )
        tests_activos.pop(interaction.channel.id, None)
        await interaction.followup.send("Cooldown de 6h aplicado. Cerrando canal...", ephemeral=True)
        try:
            await interaction.channel.send(
                f"⏰ <@{info['user_id']}> marcado como **AFK** (cooldown de 6h). Cerrando canal en 5 segundos..."
            )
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
            return await interaction.response.send_message(
                "❌ Solo el Tester asignado puede cancelar el test.", ephemeral=True
            )

        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        nombre_modo = MODOS_SUPABASE.get(info["mode"], info["mode"])
        await enviar_log(
            guild,
            f"❌ Test Cancelado — {nombre_modo}",
            f"**Jugador:** <@{info['user_id']}>\n**Tester:** <@{info['tester_id']}>\n**Cooldown:** Ninguno",
            color=COLOR_CARMESI,
        )
        tests_activos.pop(interaction.channel.id, None)
        await interaction.followup.send("Test cancelado sin cooldown. Cerrando canal...", ephemeral=True)
        try:
            await interaction.channel.send("❌ Test cancelado (sin cooldown). Cerrando canal en 5 segundos...")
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
        print(f"💎 Auto-Sync Premium completado: {revisados} cuenta(s) revisada(s), {len(cambios)} cambio(s).")


@sincronizar_premium_loop.before_loop
async def before_sync_loop():
    await bot.wait_until_ready()


# ==========================================
# COMANDOS PARA JUGADORES (#commands)
# ==========================================
@bot.command(aliases=["perfil"])
async def tiers(ctx: commands.Context, objetivo: Union[discord.Member, str, None] = None):
    if isinstance(objetivo, discord.Member):
        datos = await obtener_perfil_completo_supabase(user_id=objetivo.id)
        etiqueta = objetivo.mention
    elif isinstance(objetivo, str):
        datos = await obtener_perfil_completo_supabase(nick_busqueda=objetivo.strip())
        etiqueta = f"`{objetivo.strip()}`"
    else:
        datos = await obtener_perfil_completo_supabase(user_id=ctx.author.id)
        etiqueta = ctx.author.mention

    if not datos:
        return await ctx.send(f"ℹ️ No encontré un perfil registrado para {etiqueta}.")

    nick = datos["username"]
    region = datos["region"]
    es_prem = datos["is_premium"]
    avatar_ref = datos["mc_uuid"] if (es_prem and datos.get("mc_uuid")) else nick
    lista_tiers = datos.get("tiers", [])
    lista_tiers.sort(
        key=lambda x: ORDEN_MODOS.index(x["gamemode_id"]) if x.get("gamemode_id") in ORDEN_MODOS else 999
    )

    if lista_tiers:
        bloque_tiers = "\n".join(
            f"• **{MODOS_SUPABASE.get(t.get('gamemode_id', ''), t.get('gamemode_id', '').upper())}:** "
            f"`{t.get('tier_code', 'Unranked')}`" + (" *(Retirado)*" if t.get("is_retired") else "")
            for t in lista_tiers
        )
    else:
        bloque_tiers = "*Sin tiers registrados todavía (Unranked).*"

    embed = discord.Embed(
        title=f"Perfil PvP — {nick}",
        description=(
            "\u200b\n"
            f"• **Región:** `{region}`\n"
            f"• **Cuenta:** {'Premium' if es_prem else 'No-Premium'}\n\n"
            f"**Tiers ({len(lista_tiers)})**\n{bloque_tiers}"
        ),
        color=COLOR_BLURPLE,
    )
    embed.set_thumbnail(url=f"https://mc-heads.net/avatar/{quote(avatar_ref, safe='')}/128")
    await ctx.send(embed=embed)


@bot.command(aliases=["cd"])
async def cooldowns(ctx: commands.Context, miembro: discord.Member = None):
    objetivo = miembro or ctx.author
    prefijo = f"{objetivo.id}:"
    ahora = datetime.now(timezone.utc)
    activos = []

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
    if not activos:
        embed = discord.Embed(
            title=f"⏳ Cooldowns — {objetivo.display_name}",
            description="\u200b\n✅ Sin cooldowns activos. Puedes unirte a cualquier waitlist abierta.",
            color=COLOR_ACTIVO,
        )
    else:
        embed = discord.Embed(
            title=f"⏳ Cooldowns — {objetivo.display_name}",
            description="\u200b\n" + "\n".join(linea for _, linea in activos),
            color=COLOR_CARMESI,
        )
    await ctx.send(embed=embed)


# ==========================================
# COMANDOS DE ADMINISTRACIÓN Y MODERACIÓN
# ==========================================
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
        return await ctx.send("⚠️ Uso correcto: `!settier @usuario <modalidad> <tier>` (ej: `!settier @Herow uhc HT3`)")

    modo_id, nombre_modo = detectar_modalidad(modalidad)
    if not modo_id:
        return await ctx.send(f"❌ Modalidad no reconocida (`{modalidad}`).")

    tier_nuevo = tier.strip().upper()
    if tier_nuevo not in TIERS_VALIDOS:
        return await ctx.send(f"❌ Tier inválido (`{tier_nuevo}`). Usa uno entre **HT1** y **LT5**.")

    perfil = await obtener_registro_supabase(miembro.id, refrescar_mojang=True)
    if not perfil:
        return await ctx.send(
            f"⚠️ {miembro.mention} no tiene su cuenta verificada en `#registro`. Pídele que se registre primero."
        )

    web_ok, msg_web = await guardar_tier_supabase(
        user_id=miembro.id, nick=perfil["username"], region=perfil["region"],
        gamemode_id=modo_id, tier_code=tier_nuevo,
        mc_uuid=perfil.get("mc_uuid"), is_premium=bool(perfil.get("is_premium")),
    )
    msg_rol = await actualizar_rol_tier_modalidad(ctx.guild, miembro, modo_id, tier_nuevo)

    await enviar_log(
        ctx.guild,
        f"🛠️ Tier Asignado Manualmente — {nombre_modo}",
        (
            f"**Jugador:** {miembro.mention} (`{perfil['username']}` | `{perfil['region']}`)\n"
            f"**Admin:** {ctx.author.mention}\n"
            f"**Tier:** **{formatear_nombre_tier(tier_nuevo)}** (`{tier_nuevo}`)\n"
            f"**Web:** {'Actualizada' if web_ok else 'Con advertencia'}"
        ),
        color=discord.Color.gold(),
    )
    await ctx.send(f"{msg_web}\n{msg_rol}")


@bot.command()
async def retire(ctx: commands.Context, miembro: discord.Member = None, modalidad: str = None):
    if not es_staff(ctx.author):
        return await ctx.send("❌ Solo Staff puede usar `!retire`.")
    if not miembro or not modalidad:
        return await ctx.send("⚠️ Uso correcto: `!retire @usuario <modalidad>`")

    modo_id, nombre_modo = detectar_modalidad(modalidad)
    if not modo_id:
        return await ctx.send(f"❌ Modalidad no reconocida (`{modalidad}`).")

    perfil = await obtener_registro_supabase(miembro.id, refrescar_mojang=False)
    ok, msg = await actualizar_retiro_supabase(
        miembro.id, modo_id, retirado=True,
        nick=perfil["username"] if perfil else None,
        mc_uuid=perfil.get("mc_uuid") if perfil else None,
    )
    if ok:
        await enviar_log(
            ctx.guild, f"📌 Tier Marcado como Retirado — {nombre_modo}",
            f"**Jugador:** {miembro.mention}\n**Staff:** {ctx.author.mention}\n{msg}",
            color=discord.Color.light_grey(),
        )
    await ctx.send(msg)


@bot.command()
async def unretire(ctx: commands.Context, miembro: discord.Member = None, modalidad: str = None):
    if not es_staff(ctx.author):
        return await ctx.send("❌ Solo Staff puede usar `!unretire`.")
    if not miembro or not modalidad:
        return await ctx.send("⚠️ Uso correcto: `!unretire @usuario <modalidad>`")

    modo_id, nombre_modo = detectar_modalidad(modalidad)
    if not modo_id:
        return await ctx.send(f"❌ Modalidad no reconocida (`{modalidad}`).")

    perfil = await obtener_registro_supabase(miembro.id, refrescar_mojang=False)
    ok, msg = await actualizar_retiro_supabase(
        miembro.id, modo_id, retirado=False,
        nick=perfil["username"] if perfil else None,
        mc_uuid=perfil.get("mc_uuid") if perfil else None,
    )
    if ok:
        await enviar_log(
            ctx.guild, f"📌 Tier Reactivado — {nombre_modo}",
            f"**Jugador:** {miembro.mention}\n**Staff:** {ctx.author.mention}\n{msg}",
            color=COLOR_ACTIVO,
        )
    await ctx.send(msg)


@bot.command()
async def removetier(ctx: commands.Context, miembro: discord.Member = None, modalidad: str = None):
    if not es_staff(ctx.author):
        return await ctx.send("❌ Solo Staff puede usar `!removetier`.")
    if not miembro or not modalidad:
        return await ctx.send("⚠️ Uso correcto: `!removetier @usuario <modalidad>`")

    modo_id, nombre_modo = detectar_modalidad(modalidad)
    if not modo_id:
        return await ctx.send(f"❌ Modalidad no reconocida (`{modalidad}`).")

    perfil = await obtener_registro_supabase(miembro.id, refrescar_mojang=False)
    ok, msg_web = await eliminar_tier_supabase(
        miembro.id, modo_id,
        nick=perfil["username"] if perfil else None,
        mc_uuid=perfil.get("mc_uuid") if perfil else None,
    )
    msg_rol = await quitar_rol_tier_modalidad(ctx.guild, miembro, modo_id)
    if ok:
        await enviar_log(
            ctx.guild, f"🗑️ Tier Eliminado — {nombre_modo}",
            f"**Jugador:** {miembro.mention}\n**Staff:** {ctx.author.mention}\n{msg_web}\n{msg_rol}",
            color=COLOR_CARMESI,
        )
    await ctx.send("\n".join(x for x in (msg_web, msg_rol) if x))


@bot.command()
async def testban(ctx: commands.Context, miembro: discord.Member = None, *, motivo: str = "Sin motivo especificado"):
    if not es_staff(ctx.author):
        return await ctx.send("❌ Solo Staff puede usar `!testban`.")
    if not miembro:
        return await ctx.send("⚠️ Uso correcto: `!testban @usuario [motivo]`")

    motivo_limpio = motivo.strip()[:140] or "Sin motivo especificado"
    db_data["banned"][str(miembro.id)] = motivo_limpio

    for wl_id, est in list(waitlists_abiertas.items()):
        if miembro.id in est["queue"]:
            est["queue"].remove(miembro.id)
            wl_ch = ctx.guild.get_channel(wl_id)
            if wl_ch:
                await actualizar_paneles_cola(ctx.guild, wl_ch)

    await guardar_db(ctx.guild)
    await enviar_log(
        ctx.guild, "⛔ Usuario Bloqueado de Waitlists",
        f"**Jugador:** {miembro.mention}\n**Staff:** {ctx.author.mention}\n**Motivo:** {motivo_limpio}",
        color=COLOR_CARMESI,
    )
    await ctx.send(f"⛔ {miembro.mention} fue añadido a la **blacklist de tests**.\n• **Motivo:** {motivo_limpio}")


@bot.command()
async def testunban(ctx: commands.Context, miembro: discord.Member = None):
    if not es_staff(ctx.author):
        return await ctx.send("❌ Solo Staff puede usar `!testunban`.")
    if not miembro:
        return await ctx.send("⚠️ Uso correcto: `!testunban @usuario`")
    if str(miembro.id) not in db_data["banned"]:
        return await ctx.send(f"ℹ️ {miembro.mention} no estaba en la blacklist de tests.")

    db_data["banned"].pop(str(miembro.id), None)
    await guardar_db(ctx.guild)
    await enviar_log(
        ctx.guild, "✅ Usuario Desbloqueado de Waitlists",
        f"**Jugador:** {miembro.mention}\n**Staff:** {ctx.author.mention}", color=COLOR_ACTIVO,
    )
    await ctx.send(f"✅ {miembro.mention} fue retirado de la **blacklist de tests**.")


@bot.command()
async def setping(ctx: commands.Context, rol_ping: Union[discord.Role, str, None] = None):
    if not es_staff(ctx.author):
        return await ctx.send("❌ No tienes permisos para usar `!setping`.")
    if rol_ping is None:
        return await ctx.send("⚠️ Uso correcto: `!setping @RolPing` o `!setping off` (en el canal de waitlist).")

    if isinstance(rol_ping, str):
        if rol_ping.lower() in ("off", "none", "ninguno", "quitar"):
            db_data["ping_roles"][str(ctx.channel.id)] = 0
            await guardar_db(ctx.guild)
            return await ctx.send(f"🔕 Ping automático **desactivado** para {ctx.channel.mention}.")
        return await ctx.send("⚠️ Menciona un rol válido (`!setping @RolPing`) o escribe `!setping off`.")

    db_data["ping_roles"][str(ctx.channel.id)] = rol_ping.id
    await guardar_db(ctx.guild)
    await ctx.send(f"🔔 Rol de ping para {ctx.channel.mention} configurado en {rol_ping.mention}.")


@bot.command()
async def setlimite(ctx: commands.Context, limite: int = None):
    if not es_staff(ctx.author):
        return await ctx.send("❌ No tienes permisos para usar `!setlimite`.")
    if limite is None or limite < 1 or limite > 100:
        return await ctx.send("⚠️ Uso correcto: `!setlimite <número entre 1 y 100>` (ej: `!setlimite 15`).")

    db_data["queue_limits"][str(ctx.channel.id)] = limite
    await guardar_db(ctx.guild)
    await actualizar_paneles_cola(ctx.guild, ctx.channel)
    await ctx.send(f"✅ Límite de cola para {ctx.channel.mention} actualizado a **`{limite}`** jugadores.")


@bot.command()
async def sincronizarnicks(ctx: commands.Context):
    if not es_staff(ctx.author):
        return await ctx.send("❌ Solo Staff puede usar `!sincronizarnicks`.")

    aviso = await ctx.send("🔄 Revisando cuentas Premium en Mojang...")
    revisados, cambios, error = await sincronizar_nicks_premium(guild_log=ctx.guild)
    if error:
        return await aviso.edit(content=f"⚠️ Error durante la sincronización: `{error}`")
    if not cambios:
        return await aviso.edit(
            content=f"✅ Revisión lista (**{revisados}** cuenta(s) Premium verificada(s)). Todos los nicks están al día."
        )
    detalle = "\n".join(f"• `{v}` → **`{n}`**" for v, n, _ in cambios)
    await aviso.edit(
        content=f"✅ Se actualizaron **{len(cambios)}** nick(s) Premium en la web (de {revisados} revisados):\n{detalle}"
    )


@bot.command()
async def nopremium(ctx: commands.Context, miembro: discord.Member = None):
    if not es_staff(ctx.author):
        return await ctx.send("❌ Solo Staff puede usar `!nopremium`.")
    if not miembro:
        return await ctx.send("⚠️ Uso correcto: `!nopremium @usuario`")
    if not SUPABASE_URL or not SUPABASE_KEY:
        return await ctx.send("❌ Falta `SUPABASE_KEY` en Render.")

    discord_str = str(miembro.id)
    headers_rep = headers_supabase(prefer="return=representation")
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            for tabla in ("discord_profiles", "players"):
                await session.patch(
                    f"{SUPABASE_URL}/rest/v1/{tabla}?discord_id=eq.{discord_str}",
                    headers=headers_rep,
                    json={"mc_uuid": None, "is_premium": False},
                )
        await ctx.send(f"✅ {miembro.mention} pasó a modo **No-Premium** (UUID de Mojang desvinculado).")
    except Exception as e:
        await ctx.send(f"⚠️ Error actualizando en Supabase: `{e}`")


@bot.command()
async def resetregistro(ctx: commands.Context, miembro: discord.Member = None):
    if not es_staff(ctx.author):
        return await ctx.send("❌ Solo Staff puede usar `!resetregistro`.")
    if not miembro:
        return await ctx.send("⚠️ Uso correcto: `!resetregistro @usuario`")
    if not SUPABASE_URL or not SUPABASE_KEY:
        return await ctx.send("❌ Falta `SUPABASE_KEY` en Render.")

    discord_str = str(miembro.id)
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            await session.delete(
                f"{SUPABASE_URL}/rest/v1/discord_profiles?discord_id=eq.{discord_str}",
                headers=headers_supabase(),
            )
            await session.patch(
                f"{SUPABASE_URL}/rest/v1/players?discord_id=eq.{discord_str}",
                headers=headers_supabase(),
                json={"mc_uuid": None, "is_premium": False},
            )
        await ctx.send(
            f"🔓 Registro de {miembro.mention} reiniciado. Ya puede volver a verificar su cuenta en `#registro`."
        )
    except Exception as e:
        await ctx.send(f"⚠️ Error reiniciando registro en Supabase: `{e}`")


@bot.command()
async def instalarwaitlists(ctx: commands.Context):
    if not es_staff(ctx.author):
        return await ctx.send("❌ Solo Administradores o Staff con **Gestionar canales** pueden usar este comando.")

    instalados = []
    for canal in ctx.guild.text_channels:
        if "waitlist" not in canal.name.lower():
            continue
        modo_id, modo_display = detectar_modalidad(canal.name)
        if not modo_id:
            continue
        rol_tester = obtener_rol_tester(ctx.guild, canal)
        limite = obtener_limite_cola(canal.id)
        try:
            await canal.send(embed=embed_waitlist_cerrada(modo_display, rol_tester, limite), view=WaitlistView())
            instalados.append(f"• {canal.mention} → **{modo_display}** ({rol_tester.mention if rol_tester else '⚠️ Sin rol'})")
        except discord.Forbidden:
            instalados.append(f"• {canal.mention} → ❌ Sin permisos para escribir")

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

    limite = obtener_limite_cola(ctx.channel.id)
    try:
        await ctx.message.delete()
    except Exception:
        pass
    await ctx.channel.send(embed=embed_waitlist_cerrada(modo_display, rol_tester, limite), view=WaitlistView())


@bot.command()
async def settester(ctx: commands.Context, rol_tester: discord.Role = None):
    if not es_staff(ctx.author):
        return await ctx.send("❌ No tienes permisos para usar `!settester`.")
    if not rol_tester:
        return await ctx.send("⚠️ Uso correcto: `!settester @RolTester`")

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
        prefijo = f"{miembro.id}:"
        for k in [k for k in db_data["cooldowns"] if k.startswith(prefijo)]:
            db_data["cooldowns"].pop(k, None)
            eliminados += 1

    await guardar_db(ctx.guild)
    if eliminados:
        await ctx.send(f"✅ Se eliminaron **{eliminados}** cooldown(s) de {miembro.mention}.")
    else:
        await ctx.send(f"ℹ️ {miembro.mention} no tenía cooldowns activos.")


@bot.command()
async def debug(ctx: commands.Context):
    guild = ctx.guild
    rol_tester = obtener_rol_tester(guild, ctx.channel)
    rol_ping = obtener_rol_ping(guild, ctx.channel)
    limite = obtener_limite_cola(ctx.channel.id)
    modo_id, modo_display = detectar_modalidad(ctx.channel.name)
    ch_res = buscar_canal_por_nombre(guild, "results", excluir="high")
    ch_high = buscar_canal_high_results(guild)
    ch_reg = buscar_canal_por_nombre(guild, "registro")
    perms = ctx.channel.permissions_for(guild.me)

    embed = discord.Embed(title="🔧 Debug — PvP Players", color=discord.Color.purple())
    embed.add_field(name="Rol Tester", value=f"✅ {rol_tester.mention}" if rol_tester else "❌ Sin rol asignado", inline=True)
    embed.add_field(name="Rol Ping Queue", value=f"🔔 {rol_ping.mention}" if rol_ping else "🔕 Sin ping", inline=True)
    embed.add_field(name="Límite Cola", value=f"`{limite}` jugadores", inline=True)
    embed.add_field(name="Modalidad", value=f"✅ {modo_display}" if modo_id else "❌ No detectada", inline=True)
    embed.add_field(name="Canal registro", value=f"✅ {ch_reg.mention}" if ch_reg else "⚠️ Crea `#registro`", inline=True)
    embed.add_field(
        name="Canales Results",
        value=f"Results: {ch_res.mention if ch_res else '❌'}\nHigh: {ch_high.mention if ch_high else '❌ Crea `#high-results`'}",
        inline=True,
    )
    embed.add_field(
        name="Supabase & Auto-Sync",
        value=f"DB: {'✅' if (SUPABASE_URL and SUPABASE_KEY) else '❌'} | Sync: {'✅' if sincronizar_premium_loop.is_running() else '⚠️'} ({SYNC_PREMIUM_HORAS}h)",
        inline=True,
    )
    embed.add_field(
        name="Blacklist / Colas",
        value=f"Baneados: `{len(db_data['banned'])}` | Abiertas: `{len(waitlists_abiertas)}`",
        inline=True,
    )
    embed.add_field(
        name="Permisos Bot",
        value=f"Canales: {'✅' if perms.manage_channels else '❌'} | Roles: {'✅' if perms.manage_roles else '❌'} | Reacciones: {'✅' if perms.add_reactions else '❌'}",
        inline=False,
    )
    await ctx.send(embed=embed)


# ==========================================
# INICIO DEL BOT
# ==========================================
@bot.event
async def on_ready():
    if not getattr(bot, "views_loaded", False):
        bot.add_view(RegistroView())
        bot.add_view(WaitlistView())
        bot.add_view(TesterQueueView())
        bot.add_view(TestChannelView())
        bot.add_view(SolicitudHT3View())
        bot.add_view(HT3ChannelView())
        bot.views_loaded = True

    await bot.change_presence(
        activity=discord.Activity(type=discord.ActivityType.watching, name=BOT_STATUS_TEXT)
    )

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
