import asyncio
import json
import os
import re
from datetime import datetime, timedelta, timezone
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

COOLDOWN_NORMAL_HORAS = 72  # 3 días tras terminar test
COOLDOWN_AFK_HORAS = 6      # 6 horas por AFK
SYNC_PREMIUM_HORAS = 6      # Cada cuántas horas revisa cambios de nick en Mojang

# Paleta estilo PvPTiers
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

TIERS_VALIDOS = [
    "HT1", "MT1", "LT1",
    "HT2", "MT2", "LT2",
    "HT3", "MT3", "LT3",
    "HT4", "MT4", "LT4",
    "HT5", "MT5", "LT5",
]

HIGH_TIERS = {"HT3", "LT2", "MT2", "HT2", "LT1", "MT1", "HT1"}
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
    "tester_roles": {},  # {str(waitlist_channel_id): role_id}
    "cooldowns": {},     # {"user_id:gamemode_id": iso_utc_str}
}

waitlists_abiertas = {}   # {waitlist_channel_id: {"queue": [user_id, ...], "tester_channel_id": int}}
tester_a_waitlist = {}    # {tester_channel_id: waitlist_channel_id}
tests_activos = {}        # {test_channel_id: {"user_id": int, "tester_id": int, "mode": str, "nick": str, "region": str}}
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


def extraer_tier_de_rol(nombre_rol: str) -> str | None:
    m = re.search(r"(?<![A-Z0-9])([HML]T[1-5])(?![A-Z0-9])", nombre_rol.upper())
    return m.group(1) if m else None


def rol_es_tier_de_modalidad(nombre_rol: str, gamemode_id: str) -> bool:
    """Detecta si un rol es un tier (HT1-LT5) correspondiente a una modalidad específica."""
    if not gamemode_id:
        return False
    rname = nombre_rol.lower()
    if "tester" in rname or "overall" in rname:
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


async def actualizar_rol_tier_modalidad(
    guild: discord.Guild, miembro: discord.Member | None, gamemode_id: str, tier_nuevo: str
) -> str:
    """Quita Unranked y el tier anterior de esa modalidad, y asigna el rol del tier nuevo."""
    nombre_modo = MODOS_SUPABASE.get(gamemode_id, gamemode_id)
    rol_nuevo = None
    for r in guild.roles:
        if rol_es_tier_de_modalidad(r.name, gamemode_id) and extraer_tier_de_rol(r.name) == tier_nuevo:
            rol_nuevo = r
            break

    if not rol_nuevo:
        return (
            f"ℹ️ No existe un rol para **{tier_nuevo} {nombre_modo}** en el servidor "
            f"(ej: `{tier_nuevo} {nombre_modo}`)."
        )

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
                *roles_a_quitar,
                reason=f"Actualización de tier en {nombre_modo} a {tier_nuevo}",
            )
        if not ya_tenia:
            await miembro.add_roles(
                rol_nuevo,
                reason=f"Tier {tier_nuevo} en {nombre_modo}",
            )
    except discord.Forbidden:
        return (
            f"⚠️ No pude actualizar {rol_nuevo.mention} "
            f"(sube el rol del bot por encima de los roles de tier y Unranked)."
        )
    except Exception as e:
        return f"⚠️ Error actualizando roles: `{e}`"

    if roles_a_quitar:
        quitados = ", ".join(r.mention for r in roles_a_quitar)
        return f"🏅 Rol actualizado en **{nombre_modo}**: {quitados} → {rol_nuevo.mention}."
    if ya_tenia:
        return f"🏅 Mantiene el rol {rol_nuevo.mention}."
    return f"🏅 Rol {rol_nuevo.mention} asignado."


def buscar_canal_por_nombre(guild: discord.Guild, palabra: str, excluir: str = None):
    palabra = palabra.lower()
    excluir = excluir.lower() if excluir else None
    for ch in guild.text_channels:
        cname = ch.name.lower()
        if palabra in cname and (not excluir or excluir not in cname):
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
    if role_id and any(r.id == role_id for r in member.roles):
        return True
    return False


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
                db_data["tester_roles"].update(cargado.get("tester_roles", {}))
                db_data["cooldowns"].update(cargado.get("cooldowns", {}))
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
                fin = datetime.fromisoformat(iso_str)
                if fin > ahora:
                    limpios[k] = iso_str
            except Exception:
                pass
        db_data["cooldowns"] = limpios

        payload = f"```json\n{json.dumps(db_data, ensure_ascii=False)}\n```"
        try:
            async for msg in canal_db.history(limit=10):
                if msg.author == bot.user and msg.content.startswith("```json"):
                    await msg.edit(content=payload)
                    return
            await canal_db.send(payload)
        except Exception as e:
            print(f"⚠️ Error guardando en #bot-db: {e}")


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


async def enviar_log(guild: discord.Guild, titulo: str, descripcion: str, color=COLOR_BLURPLE):
    canal_logs = buscar_canal_por_nombre(guild, "logs-tests")
    if not canal_logs:
        return
    try:
        embed = discord.Embed(
            title=titulo,
            description=descripcion,
            color=color,
            timestamp=datetime.now(timezone.utc),
        )
        await canal_logs.send(embed=embed)
    except Exception:
        pass


# ==========================================
# API DE MOJANG (DETECCIÓN AUTOMÁTICA PREMIUM)
# ==========================================
async def consultar_mojang_por_nick(session: aiohttp.ClientSession, nick: str):
    """Devuelve (uuid_sin_guiones, nick_oficial) si existe cuenta Premium, o (None, None)."""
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
    """Devuelve (nick_actual, rate_limited) consultando el UUID inmutable en Mojang."""
    uuid_limpio = mc_uuid.replace("-", "").lower()
    urls = [
        f"https://sessionserver.mojang.com/session/minecraft/profile/{uuid_limpio}",
        f"https://api.minecraftservices.com/minecraft/profile/lookup/{uuid_limpio}",
    ]
    for url in urls:
        try:
            async with session.get(url) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    nombre = data.get("name")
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
    """Lee el perfil en discord_profiles. Si es Premium y refrescar_mojang=True, actualiza su nick en vivo."""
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
                    actualizado = await aplicar_cambio_nick_uuid(
                        session, perfil["mc_uuid"], perfil["username"], nick_actual
                    )
                    if actualizado:
                        perfil["username"] = nick_actual
            return perfil
    except Exception as e:
        print(f"⚠️ Error leyendo discord_profiles: {e}")
    return None


async def buscar_jugador_supabase(session, user_id: int, nick: str, mc_uuid: str = None):
    """Devuelve (por_discord, por_uuid, por_nick) en public.players."""
    discord_str = str(user_id)
    por_discord = None
    por_uuid = None
    por_nick = None

    async with session.get(
        f"{SUPABASE_URL}/rest/v1/players?discord_id=eq.{discord_str}&select=id,username,discord_id,mc_uuid,is_premium",
        headers=headers_supabase(),
    ) as resp:
        if resp.status == 200:
            filas = await resp.json()
            if filas:
                por_discord = filas[0]

    if mc_uuid:
        async with session.get(
            f"{SUPABASE_URL}/rest/v1/players?mc_uuid=eq.{quote(mc_uuid, safe='')}&select=id,username,discord_id,mc_uuid,is_premium",
            headers=headers_supabase(),
        ) as resp:
            if resp.status == 200:
                filas = await resp.json()
                if filas:
                    por_uuid = filas[0]

    nick_esc = quote(escapar_ilike(nick), safe="")
    async with session.get(
        f"{SUPABASE_URL}/rest/v1/players?username=ilike.{nick_esc}&select=id,username,discord_id,mc_uuid,is_premium",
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
    """Actualiza el username en discord_profiles y players para un UUID Premium."""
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
        else:
            print(f"⚠️ Conflicto actualizando players para UUID {mc_uuid} ({nick_viejo} -> {nick_nuevo}): {resp.status}")

    async with session.patch(
        f"{SUPABASE_URL}/rest/v1/discord_profiles?mc_uuid=eq.{quote(mc_uuid, safe='')}",
        headers=headers_rep,
        json={"username": nick_nuevo, "updated_at": ahora_iso},
    ) as resp:
        if resp.status in (200, 201, 204):
            ok_algo = True
        else:
            print(f"⚠️ Conflicto actualizando discord_profiles para UUID {mc_uuid}: {resp.status}")

    return ok_algo


async def sincronizar_nicks_premium(guild_log: discord.Guild = None):
    """Revisa todos los jugadores Premium por UUID en Mojang y actualiza su nick en Supabase."""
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
                        filas = await resp.json()
                        for f in filas:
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
                    print("⚠️ Mojang aplicó rate limit temporal; se continuará en el próximo ciclo.")
                    break

                if nick_actual and nick_actual != nick_guardado:
                    ok = await aplicar_cambio_nick_uuid(session, mc_uuid, nick_guardado, nick_actual)
                    if ok:
                        cambios.append((nick_guardado, nick_actual, info.get("discord_id")))

                await asyncio.sleep(0.6)

        if cambios:
            destinos = [guild_log] if guild_log else list(bot.guilds)
            lineas = []
            for viejo, nuevo, did in cambios:
                mencion = f" (<@{did}>)" if did else ""
                lineas.append(f"• `{viejo}` → **`{nuevo}`**{mencion}")
            texto = "\n".join(lineas)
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
    """Detecta automáticamente en Mojang si el nick es Premium o No-Premium y guarda/sincroniza."""
    if not SUPABASE_URL or not SUPABASE_KEY:
        return False, "⚠️ El bot no tiene configurado `SUPABASE_KEY` en Render.", False, nick, None

    discord_str = str(user_id)
    headers_rep = headers_supabase(prefer="return=representation")
    headers_upsert = headers_supabase(
        prefer="resolution=merge-duplicates,return=representation"
    )
    timeout = aiohttp.ClientTimeout(total=15)

    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            # 0. Bloquear si este Discord ya tiene una cuenta Premium vinculada
            async with session.get(
                f"{SUPABASE_URL}/rest/v1/discord_profiles"
                f"?discord_id=eq.{discord_str}&select=username,region,mc_uuid,is_premium",
                headers=headers_supabase(),
            ) as resp:
                if resp.status == 200:
                    propios = await resp.json()
                    if propios and propios[0].get("is_premium"):
                        nick_act = propios[0].get("username", nick)
                        uuid_act = propios[0].get("mc_uuid")
                        return (
                            False,
                            f"🔒 Tu cuenta **Premium** ya está vinculada permanentemente como **`{nick_act}`**.\n"
                            f"No puedes volver a registrarla; si cambias de nick en Minecraft, se actualizará sola en la web.\n"
                            f"*(Si hubo un error al vincular tu cuenta, contacta al Staff).*",
                            True,
                            nick_act,
                            uuid_act,
                        )

            # Detección automática contra Mojang
            mc_uuid, nick_oficial = await consultar_mojang_por_nick(session, nick)
            es_premium = bool(mc_uuid)
            if es_premium:
                nick = nick_oficial  # Capitalización oficial de Mojang

                # Verificar que otro Discord no tenga ese mismo UUID
                async with session.get(
                    f"{SUPABASE_URL}/rest/v1/discord_profiles"
                    f"?mc_uuid=eq.{quote(mc_uuid, safe='')}&select=discord_id,username",
                    headers=headers_supabase(),
                ) as resp:
                    if resp.status == 200:
                        filas_u = await resp.json()
                        for f in filas_u:
                            if f.get("discord_id") != discord_str:
                                return (
                                    False,
                                    f"❌ La cuenta Premium **`{nick}`** ya está vinculada a otro usuario (<@{f['discord_id']}>).",
                                    False,
                                    nick,
                                    None,
                                )

            # 1. Verificar que otro Discord no tenga ese mismo nick en discord_profiles
            nick_esc = quote(escapar_ilike(nick), safe="")
            async with session.get(
                f"{SUPABASE_URL}/rest/v1/discord_profiles"
                f"?username=ilike.{nick_esc}&select=discord_id,username",
                headers=headers_supabase(),
            ) as resp:
                if resp.status != 200:
                    detalle = (await resp.text())[:180]
                    return False, f"⚠️ Error consultando registros ({resp.status}): `{detalle}`", False, nick, None
                existentes = await resp.json()
                for fila in existentes:
                    if fila.get("discord_id") != discord_str:
                        return (
                            False,
                            f"❌ El nick **`{nick}`** ya está registrado por otro usuario (<@{fila['discord_id']}>).",
                            False,
                            nick,
                            None,
                        )

            # 2. Verificar también en public.players
            por_discord, por_uuid, por_nick = await buscar_jugador_supabase(
                session, user_id, nick, mc_uuid=mc_uuid
            )
            if por_uuid and por_uuid.get("discord_id") and por_uuid.get("discord_id") != discord_str:
                return (
                    False,
                    f"❌ La cuenta Premium **`{nick}`** ya pertenece a otro perfil en la web (<@{por_uuid['discord_id']}>).",
                    False,
                    nick,
                    None,
                )
            if por_nick:
                dueno = por_nick.get("discord_id")
                if dueno and dueno != discord_str:
                    return (
                        False,
                        f"❌ El nick **`{nick}`** ya pertenece a otro perfil en la web (<@{dueno}>).",
                        False,
                        nick,
                        None,
                    )
                if por_discord and por_nick["id"] != por_discord["id"] and not dueno:
                    return (
                        False,
                        f"⚠️ Ya existe un perfil antiguo en la web con el nick `{nick}` sin Discord vinculado. Pide a un Admin que lo limpie.",
                        False,
                        nick,
                        None,
                    )

            # 3. Guardar o actualizar en discord_profiles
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
                    detalle = (await resp.text())[:180]
                    return False, f"⚠️ Error guardando registro ({resp.status}): `{detalle}`", False, nick, None

            # 4. Si ya existe en public.players, actualizarle nick, región y estado Premium/UUID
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
                        if nick_viejo and nick_viejo.lower() != nick.lower():
                            nota_web = f"\n• **Web:** perfil actualizado de `{nick_viejo}` a `{nick}`."
                        else:
                            nota_web = "\n• **Web:** perfil sincronizado."

        tipo_txt = (
            "Premium *(permanente • Auto-Sync activo)*"
            if es_premium
            else "No-Premium *(actualizable desde registro)*"
        )
        return (
            True,
            f"• **Username:** `{nick}`\n• **Región:** `{region}`\n• **Cuenta:** {tipo_txt}{nota_web}",
            es_premium,
            nick,
            mc_uuid,
        )
    except Exception as e:
        return False, f"⚠️ Error de conexión con Supabase: `{e}`", False, nick, None


async def obtener_tier_previo_supabase(user_id: int, nick: str, gamemode_id: str, mc_uuid: str = None):
    """Busca el tier anterior por Discord ID / UUID primero (sobrevive cambios de nick)."""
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

            player_id = jugador["id"]
            async with session.get(
                f"{SUPABASE_URL}/rest/v1/player_tiers"
                f"?player_id=eq.{player_id}&gamemode_id=eq.{quote(gamemode_id, safe='')}&select=tier_code",
                headers=headers_supabase(),
            ) as resp:
                if resp.status != 200:
                    return None
                tiers = await resp.json()
                if tiers:
                    return tiers[0].get("tier_code")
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
    """Vincula por Discord ID y UUID Premium: actualiza el nick si cambió y evita duplicados."""
    if not SUPABASE_URL or not SUPABASE_KEY:
        return (
            False,
            "⚠️ Falta configurar `SUPABASE_KEY` en Render (no se actualizó la web).",
        )

    discord_str = str(user_id)
    headers_rep = headers_supabase(prefer="return=representation")
    headers_upsert = headers_supabase(
        prefer="resolution=merge-duplicates,return=representation"
    )
    timeout = aiohttp.ClientTimeout(total=15)

    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            por_discord, por_uuid, por_nick = await buscar_jugador_supabase(
                session, user_id, nick, mc_uuid=mc_uuid
            )
            nota_cambio = ""

            if por_uuid and por_uuid.get("discord_id") and por_uuid.get("discord_id") != discord_str:
                return (
                    False,
                    f"⚠️ Esa cuenta Premium ya pertenece a otro usuario (<@{por_uuid['discord_id']}>). No se actualizó la web.",
                )

            existente = por_discord or por_uuid
            if existente:
                if por_nick and por_nick["id"] != existente["id"]:
                    dueno = por_nick.get("discord_id")
                    if dueno:
                        return (
                            False,
                            f"⚠️ El nick `{nick}` ya pertenece a otro usuario (<@{dueno}>). No se actualizó la web.",
                        )
                    return (
                        False,
                        f"⚠️ Ya existe un registro antiguo con el nick `{nick}` sin Discord vinculado. Bórralo en Supabase primero.",
                    )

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
                        detalle = (await resp.text())[:180]
                        return False, f"⚠️ Error al actualizar jugador ({resp.status}): `{detalle}`"

                if nick_anterior and nick_anterior.lower() != nick.lower():
                    nota_cambio = f" *(nick actualizado: `{nick_anterior}` → `{nick}`)*"

            elif por_nick:
                dueno = por_nick.get("discord_id")
                if dueno and dueno != discord_str:
                    return (
                        False,
                        f"⚠️ El nick `{nick}` ya está vinculado a otro usuario (<@{dueno}>).",
                    )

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
                        detalle = (await resp.text())[:180]
                        return False, f"⚠️ Error al vincular jugador ({resp.status}): `{detalle}`"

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
                        detalle = (await resp.text())[:180]
                        return False, f"⚠️ Error al crear jugador ({resp.status}): `{detalle}`"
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
                    "tested_at": ahora_iso,
                },
            ) as resp:
                if resp.status not in (200, 201):
                    detalle = (await resp.text())[:180]
                    return False, f"⚠️ Error Supabase (player_tiers {resp.status}): `{detalle}`"

        nombre_modo = MODOS_SUPABASE.get(gamemode_id, gamemode_id)
        return (
            True,
            f"🌐 Web actualizada: `{nick}` → **`{tier_code}`** en **{nombre_modo}**{nota_cambio}.",
        )
    except Exception as e:
        return False, f"⚠️ Error de conexión con Supabase: `{e}`"


# ==========================================
# EMBEDS (ESTÉTICA LIMPIA ESTILO PVPTIERS)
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
            "🛑 **Proporcionar información falsa resultará en un test denegado.**"
        ),
        color=COLOR_CARMESI,
    )


def embed_waitlist_cerrada(modo_display: str, rol_tester: discord.Role | None) -> discord.Embed:
    mencion = rol_tester.mention if rol_tester else "`Sin rol asignado`"
    return discord.Embed(
        title=f"📝 Evaluation Waitlist — {modo_display}",
        description=(
            "\u200b\n"
            "La cola de evaluación se encuentra **cerrada** en este momento.\n"
            "Espera a que un tester disponible abra la waitlist para poder unirte.\n\n"
            f"• **Testers:** {mencion}\n\n"
            "• **Estado:** Cerrada\n\n"
            "🛑 **Debes tener tu cuenta verificada en el canal de registro para participar.**"
        ),
        color=COLOR_CARMESI,
    )


def embed_waitlist_abierta(
    modo_display: str,
    rol_tester: discord.Role | None,
    cola: list[int],
) -> discord.Embed:
    mencion = rol_tester.mention if rol_tester else "`Sin rol asignado`"
    if cola:
        lista = "\n".join(f"`{i + 1}.` <@{uid}>" for i, uid in enumerate(cola))
    else:
        lista = "*Cola vacía — pulsa **Unirse a la Waitlist** para entrar.*"

    return discord.Embed(
        title=f"📝 Evaluation Waitlist — {modo_display}",
        description=(
            "\u200b\n"
            "La cola de evaluación está **abierta**.\n"
            "Al unirte, serás llamado a un canal privado 1 a 1 cuando sea tu turno.\n\n"
            f"• **Testers:** {mencion}\n\n"
            f"• **En cola:** `{len(cola)}`\n\n"
            f"{lista}"
        ),
        color=COLOR_ACTIVO,
    )


def embed_panel_testers(modo_display: str, cola: list[int]) -> discord.Embed:
    if cola:
        lista = "\n".join(f"`{i + 1}.` <@{uid}>" for i, uid in enumerate(cola))
    else:
        lista = "*No hay jugadores esperando en la cola.*"
    return discord.Embed(
        title=f"⚔️ Panel de Testers — {modo_display}",
        description=(
            "\u200b\n"
            "Pulsa **Atender Siguiente** para abrir un canal privado 1 a 1 con el próximo jugador.\n\n"
            f"• **En espera:** `{len(cola)}`\n\n"
            f"{lista}"
        ),
        color=COLOR_BLURPLE,
    )


async def actualizar_paneles_cola(guild: discord.Guild, waitlist_channel: discord.TextChannel):
    modo_id, modo_display = detectar_modalidad(waitlist_channel.name)
    modo_display = modo_display or waitlist_channel.name
    rol_tester = obtener_rol_tester(guild, waitlist_channel)
    estado = waitlists_abiertas.get(waitlist_channel.id)

    async for msg in waitlist_channel.history(limit=10):
        if msg.author == bot.user and msg.embeds:
            if estado is not None:
                await msg.edit(
                    embed=embed_waitlist_abierta(modo_display, rol_tester, estado["queue"]),
                    view=WaitlistView(),
                )
            else:
                await msg.edit(
                    embed=embed_waitlist_cerrada(modo_display, rol_tester),
                    view=WaitlistView(),
                )
            break

    if estado and estado.get("tester_channel_id"):
        ch_tester = guild.get_channel(estado["tester_channel_id"])
        if ch_tester:
            async for msg in ch_tester.history(limit=10):
                if msg.author == bot.user and msg.embeds:
                    await msg.edit(
                        embed=embed_panel_testers(modo_display, estado["queue"]),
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
        if ch.name.startswith("test-"):
            t = parsear_topic(ch.topic)
            if t.get("tid") == str(tester_id):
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
        if ch.name.startswith("test-"):
            t = parsear_topic(ch.topic)
            if t.get("uid") == str(user_id):
                return ch
    return None


# ==========================================
# MODALES (REGISTRO Y ENTREGAR TIER)
# ==========================================
class RegistroModal(discord.ui.Modal, title="Verificar Cuenta de Minecraft"):
    nick_input = discord.ui.TextInput(
        label="Username de Minecraft",
        placeholder="Ej: Notch (sin espacios)",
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
                title="Cuenta Verificada",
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
                f"❌ Tier inválido (`{tier_nuevo}`). Usa uno entre **HT1** y **LT5** (ej: `LT4`, `HT4`, `LT3`).",
                ephemeral=True,
            )

        if tier_nuevo in HIGH_TIERS and not es_staff(interaction.user):
            return await interaction.response.send_message(
                "❌ Los tiers **HT3 o superiores** solo los asignan Owners/Administradores.",
                ephemeral=True,
            )

        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        gamemode_id = self.gamemode_id
        nombre_modo = MODOS_SUPABASE.get(gamemode_id, gamemode_id)

        # Leer registro actualizado (y si es Premium, consultar Mojang al instante)
        perfil = await obtener_registro_supabase(self.user_id, refrescar_mojang=True)
        nick = perfil["username"] if perfil else self.nick
        region = perfil["region"] if perfil else self.region
        mc_uuid = perfil.get("mc_uuid") if perfil else None
        is_premium = bool(perfil.get("is_premium")) if perfil else False

        if not nick or not region:
            ch_reg = buscar_canal_por_nombre(guild, "registro")
            mencion_reg = ch_reg.mention if ch_reg else "`#registro`"
            return await interaction.followup.send(
                f"⚠️ <@{self.user_id}> no tiene su cuenta verificada. Pídele que se registre primero en {mencion_reg}.",
                ephemeral=True,
            )

        # 1. Consultar rango anterior en Supabase (por Discord ID / UUID primero)
        if tier_ant_manual:
            prev_rank_legible = formatear_nombre_tier(tier_ant_manual)
        else:
            prev_code = await obtener_tier_previo_supabase(
                self.user_id, nick, gamemode_id, mc_uuid=mc_uuid
            )
            prev_rank_legible = formatear_nombre_tier(prev_code)

        rank_earned_legible = formatear_nombre_tier(tier_nuevo)

        # 2. Guardar o actualizar en Supabase (página web)
        web_ok, msg_web = await guardar_tier_supabase(
            user_id=self.user_id,
            nick=nick,
            region=region,
            gamemode_id=gamemode_id,
            tier_code=tier_nuevo,
            mc_uuid=mc_uuid,
            is_premium=is_premium,
        )

        # 3. Publicar resultado solo en #results (HT3+ lo publican Owners/Admins en #high-results)
        es_high = tier_nuevo in HIGH_TIERS
        msg_discord = ""
        if es_high:
            msg_discord = (
                "ℹ️ Tier alto (**HT3+**): no se publicó en `#high-results` "
                "(los Owners/Admins lo publican manualmente)."
            )
        else:
            canal_res = buscar_canal_por_nombre(guild, "results", excluir="high")
            if not canal_res:
                msg_discord = "⚠️ No encontré un canal con `results` en el nombre."
            else:
                avatar_ref = mc_uuid if (is_premium and mc_uuid) else nick
                embed_res = discord.Embed(
                    title=f"{nick}'s Test Results 🏆",
                    color=COLOR_BLURPLE,
                    timestamp=datetime.now(timezone.utc),
                )
                embed_res.set_thumbnail(
                    url=f"https://mc-heads.net/avatar/{quote(avatar_ref, safe='')}/128"
                )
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
                    msg_discord = f"⚠️ No tengo permisos para enviar mensajes en {canal_res.mention}."
                except Exception as e:
                    msg_discord = f"⚠️ Error publicando en {canal_res.mention}: `{e}`"

        # 4. Actualizar rol de Tier de esa modalidad (quita el anterior + Unranked y asigna el nuevo)
        miembro = guild.get_member(self.user_id)
        msg_rol = await actualizar_rol_tier_modalidad(guild, miembro, gamemode_id, tier_nuevo)

        # 5. Cooldown de 3 días + Log + Cerrar canal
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

        resumen = "\n".join(x for x in (msg_discord, msg_web, msg_rol) if x)
        await interaction.followup.send(resumen, ephemeral=True)

        canal_test = interaction.channel
        tests_activos.pop(canal_test.id, None)
        try:
            await canal_test.send(
                f"✅ Test completado para <@{self.user_id}> (**{tier_nuevo}** en **{nombre_modo}**). "
                f"Este canal se cerrará en 10 segundos."
            )
            await asyncio.sleep(10)
            await canal_test.delete(reason="Test finalizado")
        except Exception:
            pass


# ==========================================
# VISTAS PERSISTENTES (BOTONES LIMPIOS)
# ==========================================
class RegistroView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Verificar Cuenta",
        style=discord.ButtonStyle.primary,
        custom_id="reg_abrir_modal",
    )
    async def abrir_registro(self, interaction: discord.Interaction, button: discord.ui.Button):
        perfil = await obtener_registro_supabase(
            interaction.user.id, refrescar_mojang=False, timeout_seg=2.0
        )
        if perfil and perfil.get("is_premium"):
            return await interaction.response.send_message(
                f"🔒 Tu cuenta **Premium** ya está vinculada permanentemente como **`{perfil['username']}`** (`{perfil['region']}`).\n"
                f"No necesitas volver a registrarte: si cambias de nick en Minecraft, se actualizará solo en la web.\n"
                f"*(Si hubo un error al vincular tu cuenta, contacta al Staff).*",
                ephemeral=True,
            )
        await interaction.response.send_modal(RegistroModal())

    @discord.ui.button(
        label="Ver Perfil",
        style=discord.ButtonStyle.primary,
        custom_id="reg_ver_perfil",
    )
    async def ver_perfil(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        perfil = await obtener_registro_supabase(interaction.user.id, refrescar_mojang=True)
        if not perfil:
            return await interaction.followup.send(
                "ℹ️ Todavía no has verificado tu cuenta. Pulsa **Verificar Cuenta** para empezar.",
                ephemeral=True,
            )
        nick = perfil["username"]
        region = perfil["region"]
        es_prem = bool(perfil.get("is_premium"))
        tipo = "Premium *(permanente • Auto-Sync activo)*" if es_prem else "No-Premium"
        avatar_ref = perfil["mc_uuid"] if (es_prem and perfil.get("mc_uuid")) else nick

        embed = discord.Embed(
            title="Perfil de Evaluación",
            description=(
                "\u200b\n"
                f"• **Username:** `{nick}`\n"
                f"• **Región:** `{region}`\n"
                f"• **Cuenta:** {tipo}"
            ),
            color=COLOR_BLURPLE,
        )
        embed.set_thumbnail(url=f"https://mc-heads.net/avatar/{quote(avatar_ref, safe='')}/128")
        await interaction.followup.send(embed=embed, ephemeral=True)


class WaitlistView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Unirse a la Waitlist", style=discord.ButtonStyle.primary, custom_id="wl_unirse")
    async def unirse(self, interaction: discord.Interaction, button: discord.ui.Button):
        canal = interaction.channel
        guild = interaction.guild
        user = interaction.user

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

        # Verificar registro (y refrescar nick en vivo si es Premium)
        await interaction.response.defer(ephemeral=True)
        perfil = await obtener_registro_supabase(user.id, refrescar_mojang=True)
        if not perfil:
            ch_reg = buscar_canal_por_nombre(guild, "registro")
            mencion_reg = ch_reg.mention if ch_reg else "`#registro`"
            return await interaction.followup.send(
                f"⚠️ Primero verifica tu cuenta en {mencion_reg} para poder entrar a una waitlist.",
                ephemeral=True,
            )

        estado_actual = waitlists_abiertas.get(canal.id)
        if estado_actual is None:
            return await interaction.followup.send(
                "🔒 La waitlist se acaba de cerrar.", ephemeral=True
            )
        if user.id in estado_actual["queue"]:
            pos = estado_actual["queue"].index(user.id) + 1
            return await interaction.followup.send(
                f"ℹ️ Ya estás en la cola (posición **#{pos}**).", ephemeral=True
            )

        estado_actual["queue"].append(user.id)
        pos = len(estado_actual["queue"])
        await interaction.followup.send(
            f"✅ Entraste a la waitlist de **{modo_display}** como **`{perfil['username']}`** (`{perfil['region']}`) — posición **#{pos}**.",
            ephemeral=True,
        )
        await actualizar_paneles_cola(guild, canal)

    @discord.ui.button(label="Salir", style=discord.ButtonStyle.danger, custom_id="wl_salir")
    async def salir(self, interaction: discord.Interaction, button: discord.ui.Button):
        canal = interaction.channel
        guild = interaction.guild
        estado = waitlists_abiertas.get(canal.id)

        if not estado or interaction.user.id not in estado["queue"]:
            return await interaction.response.send_message(
                "ℹ️ No estás en esta waitlist.", ephemeral=True
            )

        estado["queue"].remove(interaction.user.id)
        await interaction.response.send_message(
            "Saliste de la waitlist.", ephemeral=True
        )
        await actualizar_paneles_cola(guild, canal)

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
            return await interaction.response.send_message(
                "ℹ️ Esta waitlist ya está abierta.", ephemeral=True
            )

        await interaction.response.defer(ephemeral=True)
        rol_tester = obtener_rol_tester(guild, canal)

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
                    "❌ No tengo permiso de **Gestionar canales** para crear el canal de testers.",
                    ephemeral=True,
                )
        else:
            try:
                await ch_testers.edit(topic=f"waitlist_id={canal.id}|mode={modo_id}")
            except Exception:
                pass

        waitlists_abiertas[canal.id] = {
            "queue": [],
            "tester_channel_id": ch_testers.id,
        }
        tester_a_waitlist[ch_testers.id] = canal.id

        await ch_testers.send(
            content=rol_tester.mention if rol_tester else interaction.user.mention,
            embed=embed_panel_testers(modo_display, []),
            view=TesterQueueView(),
        )
        await actualizar_paneles_cola(guild, canal)
        await interaction.followup.send(
            f"✅ Queue de **{modo_display}** abierta. Panel de testers en {ch_testers.mention}.",
            ephemeral=True,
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
            return await interaction.response.send_message(
                "ℹ️ Esta waitlist ya estaba cerrada.", ephemeral=True
            )

        await interaction.response.defer(ephemeral=True)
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
                "❌ Esta queue no está activa. Ábrela de nuevo desde el canal de waitlist.",
                ephemeral=True,
            )

        if not es_tester_de_canal(tester, wl_id):
            return await interaction.response.send_message(
                "❌ No tienes permiso de Tester para esta modalidad.", ephemeral=True
            )

        test_previo = tester_tiene_test_activo(guild, tester.id)
        if test_previo:
            return await interaction.response.send_message(
                f"⚠️ Ya estás atendiendo un test en {test_previo.mention}. Termina o cancélalo antes de tomar otro.",
                ephemeral=True,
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
            miembro = guild.get_member(uid)
            if miembro:
                jugador = miembro
                break

        if not jugador:
            if wl_channel:
                await actualizar_paneles_cola(guild, wl_channel)
            return await interaction.followup.send(
                "ℹ️ Los usuarios en cola ya no estaban en el servidor.", ephemeral=True
            )

        # Cargar datos registrados (con chequeo en vivo si es Premium)
        perfil = await obtener_registro_supabase(jugador.id, refrescar_mojang=True)
        nick = perfil["username"] if perfil else ""
        region = perfil["region"] if perfil else ""
        es_prem = bool(perfil.get("is_premium")) if perfil else False
        avatar_ref = (perfil["mc_uuid"] if (es_prem and perfil.get("mc_uuid")) else nick) if perfil else ""

        nombre_limpio = "".join(c for c in jugador.name.lower() if c.isalnum())[:12] or "player"
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            guild.me: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                manage_channels=True,
                embed_links=True,
                read_message_history=True,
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
                    "uid": jugador.id,
                    "tid": tester.id,
                    "mode": modo_id,
                    "nick": nick,
                    "region": region,
                }),
                reason=f"Test 1 a 1 ({modo_display}) entre {tester} y {jugador}",
            )
        except discord.Forbidden:
            estado["queue"].insert(0, jugador.id)
            return await interaction.followup.send(
                "❌ No tengo permiso de **Gestionar canales** para crear la sala privada.",
                ephemeral=True,
            )

        tests_activos[ch_test.id] = {
            "user_id": jugador.id,
            "tester_id": tester.id,
            "mode": modo_id,
            "nick": nick,
            "region": region,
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
            embed_inicio.set_thumbnail(
                url=f"https://mc-heads.net/avatar/{quote(avatar_ref, safe='')}/128"
            )

        await ch_test.send(
            content=f"{tester.mention} {jugador.mention}",
            embed=embed_inicio,
            view=TestChannelView(),
        )

        if wl_channel:
            await actualizar_paneles_cola(guild, wl_channel)

        await interaction.followup.send(
            f"✅ Canal privado creado: {ch_test.mention}", ephemeral=True
        )


class TestChannelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Entregar Tier", style=discord.ButtonStyle.success, custom_id="test_entregar")
    async def entregar_tier(self, interaction: discord.Interaction, button: discord.ui.Button):
        info = obtener_datos_test(interaction.channel)
        if not info:
            return await interaction.response.send_message(
                "❌ No encontré información de este test.", ephemeral=True
            )
        if interaction.user.id != info["tester_id"] and not es_staff(interaction.user):
            return await interaction.response.send_message(
                "❌ Solo el Tester asignado a este canal puede entregar el tier.",
                ephemeral=True,
            )

        await interaction.response.send_modal(
            EntregarTierModal(
                user_id=info["user_id"],
                tester_id=info["tester_id"],
                gamemode_id=info["mode"],
                nick=info.get("nick", ""),
                region=info.get("region", ""),
            )
        )

    @discord.ui.button(label="AFK (6h)", style=discord.ButtonStyle.secondary, custom_id="test_afk")
    async def marcar_afk(self, interaction: discord.Interaction, button: discord.ui.Button):
        info = obtener_datos_test(interaction.channel)
        if not info:
            return await interaction.response.send_message(
                "❌ No encontré información de este test.", ephemeral=True
            )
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
            return await interaction.response.send_message(
                "❌ No encontré información de este test.", ephemeral=True
            )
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
            await interaction.channel.send(
                "❌ Test cancelado (sin cooldown). Cerrando canal en 5 segundos..."
            )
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
# COMANDOS DE ADMINISTRACIÓN Y DIAGNÓSTICO
# ==========================================
@bot.command()
async def registro(ctx: commands.Context):
    """Publica el panel permanente de Registro con detección automática de Premium."""
    if not es_staff(ctx.author):
        return await ctx.send("❌ No tienes permisos para usar `!registro`.")

    try:
        await ctx.message.delete()
    except Exception:
        pass

    await ctx.channel.send(
        embed=embed_panel_registro(ctx.guild),
        view=RegistroView(),
    )


@bot.command()
async def settier(ctx: commands.Context, miembro: discord.Member = None, modalidad: str = None, tier: str = None):
    """Actualiza el tier en la web y el rol en Discord sin publicar en #results ni #high-results."""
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
        user_id=miembro.id,
        nick=perfil["username"],
        region=perfil["region"],
        gamemode_id=modo_id,
        tier_code=tier_nuevo,
        mc_uuid=perfil.get("mc_uuid"),
        is_premium=bool(perfil.get("is_premium")),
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
async def sincronizarnicks(ctx: commands.Context):
    """Fuerza la revisión de cambios de nick en Mojang para todas las cuentas Premium."""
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
    """Desvincula el UUID de Mojang de un usuario si es No-Premium usando un nick Premium ajeno."""
    if not es_staff(ctx.author):
        return await ctx.send("❌ Solo Staff puede usar `!nopremium`.")
    if not miembro:
        return await ctx.send("⚠️ Uso correcto: `!nopremium @usuario`")
    if not SUPABASE_URL or not SUPABASE_KEY:
        return await ctx.send("❌ Falta `SUPABASE_KEY` en Render.")

    discord_str = str(miembro.id)
    headers_rep = headers_supabase(prefer="return=representation")
    timeout = aiohttp.ClientTimeout(total=15)

    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for tabla in ("discord_profiles", "players"):
                await session.patch(
                    f"{SUPABASE_URL}/rest/v1/{tabla}?discord_id=eq.{discord_str}",
                    headers=headers_rep,
                    json={"mc_uuid": None, "is_premium": False},
                )
        await ctx.send(
            f"✅ {miembro.mention} pasó a modo **No-Premium** (UUID de Mojang desvinculado)."
        )
    except Exception as e:
        await ctx.send(f"⚠️ Error actualizando en Supabase: `{e}`")


@bot.command()
async def resetregistro(ctx: commands.Context, miembro: discord.Member = None):
    """Permite a un usuario volver a vincular su cuenta sin borrar sus tiers."""
    if not es_staff(ctx.author):
        return await ctx.send("❌ Solo Staff puede usar `!resetregistro`.")
    if not miembro:
        return await ctx.send("⚠️ Uso correcto: `!resetregistro @usuario`")
    if not SUPABASE_URL or not SUPABASE_KEY:
        return await ctx.send("❌ Falta `SUPABASE_KEY` en Render.")

    discord_str = str(miembro.id)
    timeout = aiohttp.ClientTimeout(total=15)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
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
        try:
            await canal.send(
                embed=embed_waitlist_cerrada(modo_display, rol_tester),
                view=WaitlistView(),
            )
            estado_rol = rol_tester.mention if rol_tester else "⚠️ Sin rol"
            instalados.append(f"• {canal.mention} → **{modo_display}** ({estado_rol})")
        except discord.Forbidden:
            instalados.append(f"• {canal.mention} → ❌ Sin permisos para escribir")

    await guardar_db(ctx.guild)
    if not instalados:
        return await ctx.send("⚠️ No encontré canales con `waitlist` en el nombre.")

    embed = discord.Embed(
        title="✅ Waitlists Instaladas",
        description="\n".join(instalados),
        color=COLOR_ACTIVO,
    )
    await ctx.send(embed=embed)


@bot.command()
async def panel(ctx: commands.Context, rol_tester: discord.Role = None):
    if not es_staff(ctx.author):
        return await ctx.send("❌ No tienes permisos para usar `!panel`.")

    modo_id, modo_display = detectar_modalidad(ctx.channel.name)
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

    await ctx.channel.send(
        embed=embed_waitlist_cerrada(modo_display, rol_tester),
        view=WaitlistView(),
    )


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
        return await ctx.send("⚠️ Uso: `!quitarcooldown @usuario` o `!quitarcooldown @usuario sword`")

    eliminados = 0
    if modalidad:
        modo_id, _ = detectar_modalidad(modalidad)
        clave = f"{miembro.id}:{modo_id or modalidad.lower()}"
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
    modo_id, modo_display = detectar_modalidad(ctx.channel.name)
    ch_res = buscar_canal_por_nombre(guild, "results", excluir="high")
    ch_high = buscar_canal_por_nombre(guild, "high-results")
    ch_reg = buscar_canal_por_nombre(guild, "registro")
    perms = ctx.channel.permissions_for(guild.me)

    embed = discord.Embed(
        title="🔧 Debug — PvP Players",
        color=discord.Color.purple(),
    )
    embed.add_field(
        name="Rol Tester de este canal",
        value=f"✅ {rol_tester.mention}" if rol_tester else "❌ Sin rol asignado",
        inline=True,
    )
    embed.add_field(
        name="Modalidad detectada",
        value=f"✅ {modo_display}" if modo_id else "❌ No detectada",
        inline=True,
    )
    embed.add_field(
        name="Canal registro",
        value=f"✅ {ch_reg.mention}" if ch_reg else "⚠️ Crea un canal con `registro` en el nombre",
        inline=True,
    )
    embed.add_field(
        name="Canal results",
        value=f"✅ {ch_res.mention}" if ch_res else "❌ No encontrado",
        inline=True,
    )
    embed.add_field(
        name="Canal high-results",
        value=f"✅ {ch_high.mention} (manual)" if ch_high else "ℹ️ Manual por Staff",
        inline=True,
    )
    embed.add_field(
        name="Conexión Supabase",
        value="✅ Clave configurada" if (SUPABASE_URL and SUPABASE_KEY) else "❌ Falta `SUPABASE_KEY` en Render",
        inline=True,
    )
    embed.add_field(
        name="Auto-Sync Premium",
        value=f"✅ Activo (cada {SYNC_PREMIUM_HORAS}h)" if sincronizar_premium_loop.is_running() else "⚠️ Inactivo",
        inline=True,
    )
    embed.add_field(
        name="Permisos Bot",
        value=(
            f"Canales: {'✅' if perms.manage_channels else '❌'} | "
            f"Roles: {'✅' if perms.manage_roles else '❌'} | "
            f"Reacciones: {'✅' if perms.add_reactions else '❌'}"
        ),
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
        bot.views_loaded = True

    for guild in bot.guilds:
        await cargar_db(guild)

    if not sincronizar_premium_loop.is_running():
        sincronizar_premium_loop.start()

    print(f"✅ Bot conectado como {bot.user} (ID: {bot.user.id})")


if __name__ == "__main__":
    keep_alive()
    if not DISCORD_TOKEN:
        raise RuntimeError("Falta la variable de entorno DISCORD_TOKEN.")
    bot.run(DISCORD_TOKEN)
