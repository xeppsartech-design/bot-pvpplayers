import asyncio
from datetime import datetime, timezone
import os
import time
from urllib.parse import quote
import aiohttp
import discord
from discord.ext import commands
from keep_alive import keep_alive

# ===================== CONFIGURACIÓN =====================
MAX_USUARIOS = 6
COOLDOWN_DIAS = 3
COOLDOWN_SEGUNDOS = COOLDOWN_DIAS * 24 * 60 * 60
COOLDOWN_AFK_HORAS = 6
COOLDOWN_AFK_SEGUNDOS = COOLDOWN_AFK_HORAS * 60 * 60
LIMITAR_TESTER_A_UNO = True

ROL_TESTER_DEFAULT = "Tester"
CATEGORIA_ATENCIONES = "ATENCIONES"
CANAL_DB = "bot-db"
CANAL_LOGS = "logs-tests"

# Supabase (se configuran en Environment Variables de Render)
SUPABASE_URL = os.environ.get(
    "SUPABASE_URL", "https://dzvykwoccbkutgjuugsx.supabase.co"
).strip().rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "").strip()

TIERS_VALIDOS = {
    "HT1", "MT1", "LT1",
    "HT2", "MT2", "LT2",
    "HT3", "MT3", "LT3",
    "HT4", "MT4", "LT4",
    "HT5", "MT5", "LT5",
}

# Desde HT3 hacia arriba se publican en high-results
TIERS_HIGH_RESULTS = {"HT1", "MT1", "LT1", "HT2", "MT2", "LT2", "HT3"}

# Reacciones automáticas debajo de cada resultado (igual a la imagen)
REACCIONES_RESULTADO = ("👑", "🥳", "😱", "😭", "😂", "💀")

# Mapeo exacto con los gamemode_id de tu Supabase / app.js
MODOS_SUPABASE = {
    "vanilla": "Crystal",
    "sword": "Sword",
    "nethpot": "NetherPot",
    "uhc": "UHC",
    "axe": "Axe",
    "pot": "Diamond Pot",
    "smp": "SMP",
    "mace": "Mace",
    "spearmace": "Spear Mace",
    "dsmp": "DSMP",
}

ALIAS_MODOS = {
    "crystal": "vanilla",
    "vanilla": "vanilla",
    "cpvp": "vanilla",
    "sword": "sword",
    "nethpot": "nethpot",
    "netherpot": "nethpot",
    "neth": "nethpot",
    "uhc": "uhc",
    "axe": "axe",
    "diamondpot": "pot",
    "diamond pot": "pot",
    "diapot": "pot",
    "pot": "pot",
    "dsmp": "dsmp",
    "smp": "smp",
    "spearmace": "spearmace",
    "spear mace": "spearmace",
    "spear-mace": "spearmace",
    "spear": "spearmace",
    "mace": "mace",
}
# =========================================================

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
bot = commands.Bot(command_prefix="!", intents=intents)

colas = {}
roles_por_canal = {}
atenciones_activas = {}
testers_ocupados = {}
cooldowns = {}
stats_testers = {}
inicializado = False


def limpiar_texto_topic(texto: str) -> str:
    return texto.replace("|", "").replace(":", "").strip()


def parsear_topic(topic=None) -> dict:
    datos = {}
    if not topic:
        return datos
    for parte in topic.split("|"):
        if ":" in parte:
            k, v = parte.split(":", 1)
            datos[k.strip()] = v.strip()
    return datos


def construir_topic(info: dict) -> str:
    return (
        f"tester:{info['tester_id']}|user:{info['user_id']}|queue:{info['queue_id']}"
        f"|nick:{info.get('nick', '')}|region:{info.get('region', '')}"
        f"|start:{info.get('start', int(time.time()))}"
    )


def formatear_duracion(segundos: int) -> str:
    segundos = max(0, int(segundos))
    minutos, seg = divmod(segundos, 60)
    horas, minutos = divmod(minutos, 60)
    if horas:
        return f"{horas}h {minutos}m {seg}s"
    if minutos:
        return f"{minutos}m {seg}s"
    return f"{seg}s"


def formatear_nombre_tier(codigo: str) -> str:
    if not codigo:
        return "Unranked"
    c = codigo.strip().upper()
    if c in ("UNRANKED", "SIN TIER", "NONE", "N/A"):
        return "Unranked"
    prefijos = {"HT": "High Tier", "MT": "Mid Tier", "LT": "Low Tier"}
    if len(c) == 3 and c[:2] in prefijos and c[2].isdigit():
        return f"{prefijos[c[:2]]} {c[2]}"
    return codigo.strip()


def resolver_gamemode_id(texto: str):
    if not texto:
        return None
    limpio = texto.strip().lower().replace("_", " ")
    if limpio in ALIAS_MODOS:
        return ALIAS_MODOS[limpio]
    sin_espacios = limpio.replace(" ", "").replace("-", "")
    if sin_espacios in ALIAS_MODOS:
        return ALIAS_MODOS[sin_espacios]
    for clave in sorted(ALIAS_MODOS.keys(), key=len, reverse=True):
        if clave in limpio or clave in sin_espacios:
            return ALIAS_MODOS[clave]
    return None


def get_cola(channel_id: int) -> dict:
    if channel_id not in colas:
        colas[channel_id] = {
            "abierta": False,
            "usuarios": [],
            "tester_channel_id": None,
            "tester_message_id": None,
            "panel_message_id": None,
        }
    return colas[channel_id]


def obtener_todos_roles_tester(guild: discord.Guild) -> list:
    return [r for r in guild.roles if "tester" in r.name.lower()]


def obtener_rol_tester_canal(guild: discord.Guild, channel_id: int):
    # 1. Rol configurado con !panel @Rol o !settester @Rol
    rol_id = roles_por_canal.get(channel_id)
    if rol_id:
        rol = guild.get_role(rol_id)
        if rol:
            return rol

    # 2. Detección automática emparejando la modalidad del canal con el rol de Tester
    canal = guild.get_channel(channel_id)
    if canal:
        gid_canal = resolver_gamemode_id(canal.name)
        if gid_canal:
            for rol in obtener_todos_roles_tester(guild):
                nombre_sin_tester = rol.name.lower().replace("tester", "").strip()
                if resolver_gamemode_id(nombre_sin_tester) == gid_canal:
                    return rol

        nombre_canal = canal.name.lower()
        candidatos = []
        for rol in obtener_todos_roles_tester(guild):
            mod = rol.name.lower().replace("tester", "").strip()
            if mod:
                candidatos.append((len(mod), mod, rol))
        for _, mod, rol in sorted(candidatos, key=lambda x: x[0], reverse=True):
            if mod in nombre_canal:
                return rol

    # 3. Respaldo al rol general "Tester"
    return discord.utils.get(guild.roles, name=ROL_TESTER_DEFAULT)


def es_tester_de_canal(member: discord.Member, channel_id: int) -> bool:
    rol = obtener_rol_tester_canal(member.guild, channel_id)
    return rol is not None and rol in member.roles


def detectar_modalidad_canal(guild: discord.Guild, channel_id: int) -> str:
    canal = guild.get_channel(channel_id)
    if canal:
        gid = resolver_gamemode_id(canal.name)
        if gid:
            return MODOS_SUPABASE[gid]
    rol = obtener_rol_tester_canal(guild, channel_id)
    if rol:
        mod = rol.name.lower().replace("tester", "").strip()
        gid = resolver_gamemode_id(mod)
        if gid:
            return MODOS_SUPABASE[gid]
    return ""


# ---------------- SUPABASE (LECTURA + ACTUALIZACIÓN WEB) ----------------

def headers_supabase(prefer: str = None) -> dict:
    headers = {
        "apikey": SUPABASE_KEY,
        "Content-Type": "application/json",
    }
    if SUPABASE_KEY.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {SUPABASE_KEY}"
    if prefer:
        headers["Prefer"] = prefer
    return headers


async def obtener_tier_previo_supabase(nick: str, gamemode_id: str):
    """Consulta el tier anterior real del jugador en esa modalidad (None si es nuevo)."""
    if not SUPABASE_URL or not SUPABASE_KEY:
        return None

    timeout = aiohttp.ClientTimeout(total=10)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                f"{SUPABASE_URL}/rest/v1/players?username=eq.{quote(nick)}&select=id",
                headers=headers_supabase(),
            ) as resp:
                if resp.status != 200:
                    return None
                jugadores = await resp.json()
                if not jugadores:
                    return None
                player_id = jugadores[0]["id"]

            async with session.get(
                f"{SUPABASE_URL}/rest/v1/player_tiers"
                f"?player_id=eq.{player_id}&gamemode_id=eq.{quote(gamemode_id)}&select=tier_code",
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
    nick: str, region: str, gamemode_id: str, tier_code: str
):
    """Crea al jugador si es nuevo o actualiza su tier y región si ya existía."""
    if not SUPABASE_URL or not SUPABASE_KEY:
        return (
            False,
            "⚠️ Falta configurar `SUPABASE_KEY` en Render (no se actualizó la web).",
        )

    headers = headers_supabase(
        prefer="resolution=merge-duplicates,return=representation"
    )
    timeout = aiohttp.ClientTimeout(total=15)

    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            # 1. Crear o actualizar jugador en `players`
            async with session.post(
                f"{SUPABASE_URL}/rest/v1/players?on_conflict=username",
                headers=headers,
                json={"username": nick, "region": region},
            ) as resp:
                if resp.status not in (200, 201):
                    detalle = (await resp.text())[:180]
                    return False, f"⚠️ Error Supabase (players {resp.status}): `{detalle}`"
                filas = await resp.json()
                if not filas:
                    return False, "⚠️ Supabase no devolvió el ID del jugador."
                player_id = filas[0]["id"]

            # 2. Insertar o actualizar tier en `player_tiers`
            ahora_iso = datetime.now(timezone.utc).isoformat()
            async with session.post(
                f"{SUPABASE_URL}/rest/v1/player_tiers?on_conflict=player_id,gamemode_id",
                headers=headers,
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
        return True, f"🌐 Web actualizada: `{nick}` → **`{tier_code}`** en **{nombre_modo}**."
    except Exception as e:
        return False, f"⚠️ Error de conexión con Supabase: `{e}`"


# ---------------- CANALES INTERNOS Y PERSISTENCIA ----------------

async def obtener_o_crear_categoria(guild: discord.Guild, nombre: str):
    cat = discord.utils.find(
        lambda c: c.name.lower() == nombre.lower(), guild.categories
    )
    if cat:
        return cat
    try:
        return await guild.create_category(
            name=nombre, reason="Categoría para canales privados 1 a 1"
        )
    except Exception as e:
        print(f"⚠️ No se pudo crear categoría {nombre}: {e}")
        return None


async def obtener_canal_privado_admin(
    guild: discord.Guild, nombre: str, topic: str
):
    canal = discord.utils.get(guild.text_channels, name=nombre)
    if canal:
        return canal

    overwrites = {
        guild.default_role: discord.PermissionOverwrite(
            view_channel=False, send_messages=False
        ),
        guild.me: discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            manage_channels=True,
            manage_messages=True,
        ),
    }
    for r in obtener_todos_roles_tester(guild):
        overwrites[r] = discord.PermissionOverwrite(
            view_channel=False, send_messages=False
        )

    try:
        return await guild.create_text_channel(
            name=nombre,
            overwrites=overwrites,
            topic=topic,
            reason=f"Canal interno automático #{nombre}",
        )
    except Exception as e:
        print(f"⚠️ No se pudo crear #{nombre}: {e}")
        return None


def buscar_canal_resultados(guild: discord.Guild, es_high: bool):
    if es_high:
        canal = discord.utils.find(
            lambda c: "high-results" in c.name.lower()
            or "high_results" in c.name.lower(),
            guild.text_channels,
        )
        if canal:
            return canal

    return discord.utils.find(
        lambda c: "results" in c.name.lower() and "high" not in c.name.lower(),
        guild.text_channels,
    )


async def cargar_y_limpiar_db(guild: discord.Guild):
    canal = discord.utils.get(guild.text_channels, name=CANAL_DB)
    if not canal:
        return

    ahora = time.time()
    ultimos_cd = {}
    ultimos_rol = {}
    mensajes_obsoletos = []

    try:
        async for msg in canal.history(limit=1000, oldest_first=True):
            partes = msg.content.strip().split("|")
            try:
                if len(partes) == 4 and partes[0] == "CD":
                    clave = (int(partes[1]), int(partes[2]))
                    exp = int(partes[3])
                    if clave in ultimos_cd:
                        mensajes_obsoletos.append(ultimos_cd[clave])
                    if exp > ahora:
                        cooldowns[clave] = exp
                        ultimos_cd[clave] = msg
                    else:
                        cooldowns.pop(clave, None)
                        ultimos_cd.pop(clave, None)
                        mensajes_obsoletos.append(msg)

                elif len(partes) == 3 and partes[0] == "DEL":
                    clave = (int(partes[1]), int(partes[2]))
                    if clave in ultimos_cd:
                        mensajes_obsoletos.append(ultimos_cd.pop(clave))
                    cooldowns.pop(clave, None)
                    mensajes_obsoletos.append(msg)

                elif len(partes) == 3 and partes[0] == "ROLE":
                    ch_id = int(partes[1])
                    rol_id = int(partes[2])
                    if ch_id in ultimos_rol:
                        mensajes_obsoletos.append(ultimos_rol[ch_id])
                    roles_por_canal[ch_id] = rol_id
                    ultimos_rol[ch_id] = msg
            except ValueError:
                continue

        if mensajes_obsoletos:
            for viejo in mensajes_obsoletos[:40]:
                try:
                    await viejo.delete()
                    await asyncio.sleep(0.4)
                except Exception:
                    break
    except Exception as e:
        print(f"⚠️ Error al cargar #{CANAL_DB} en {guild.name}: {e}")


async def guardar_rol_canal(guild: discord.Guild, channel_id: int, role_id: int):
    roles_por_canal[channel_id] = role_id
    canal_db = await obtener_canal_privado_admin(
        guild,
        CANAL_DB,
        "Base de datos interna (cooldowns y roles por modalidad). No borrar.",
    )
    if canal_db:
        try:
            await canal_db.send(f"ROLE|{channel_id}|{role_id}")
        except Exception as e:
            print(f"⚠️ Error al guardar rol de canal: {e}")


async def cargar_ranking_testers(guild: discord.Guild):
    canal = discord.utils.get(guild.text_channels, name=CANAL_LOGS)
    if not canal:
        return

    conteo = stats_testers.setdefault(guild.id, {})
    try:
        async for msg in canal.history(limit=1000):
            if not msg.embeds:
                continue
            footer = msg.embeds[0].footer.text or ""
            info = parsear_topic(footer)
            if info.get("estado") == "completado" and "tester_id" in info:
                try:
                    t_id = int(info["tester_id"])
                    conteo[t_id] = conteo.get(t_id, 0) + 1
                except ValueError:
                    continue
    except Exception as e:
        print(f"⚠️ Error al cargar ranking de testers en {guild.name}: {e}")


async def reconstruir_atenciones_activas(guild: discord.Guild):
    for canal in guild.text_channels:
        info = parsear_topic(canal.topic)
        if "tester" in info and "user" in info and "queue" in info:
            try:
                t_id = int(info["tester"])
                u_id = int(info["user"])
                q_id = int(info["queue"])
                inicio = int(info.get("start", time.time()))
                atenciones_activas[canal.id] = {
                    "user_id": u_id,
                    "queue_id": q_id,
                    "tester_id": t_id,
                    "nick": info.get("nick", ""),
                    "region": info.get("region", ""),
                    "start": inicio,
                    "tier_entregado": None,
                    "welcome_msg_id": None,
                }
                testers_ocupados[t_id] = canal.id
            except ValueError:
                continue


async def registrar_cooldown(
    guild: discord.Guild,
    channel_id: int,
    user_id: int,
    segundos: int = COOLDOWN_SEGUNDOS,
):
    expira = int(time.time()) + segundos
    cooldowns[(channel_id, user_id)] = expira

    canal_db = await obtener_canal_privado_admin(
        guild,
        CANAL_DB,
        "Base de datos interna (cooldowns y roles por modalidad). No borrar.",
    )
    if canal_db:
        try:
            await canal_db.send(f"CD|{channel_id}|{user_id}|{expira}")
        except Exception as e:
            print(f"⚠️ Error al guardar cooldown: {e}")


async def borrar_cooldown(guild: discord.Guild, channel_id: int, user_id: int):
    cooldowns.pop((channel_id, user_id), None)
    canal_db = discord.utils.get(guild.text_channels, name=CANAL_DB)
    if canal_db:
        try:
            await canal_db.send(f"DEL|{channel_id}|{user_id}")
        except Exception as e:
            print(f"⚠️ Error al borrar cooldown: {e}")


def obtener_cooldown_activo(channel_id: int, user_id: int):
    expira = cooldowns.get((channel_id, user_id))
    if not expira:
        return None
    if expira <= time.time():
        cooldowns.pop((channel_id, user_id), None)
        return None
    return expira


async def registrar_log_test(
    guild: discord.Guild,
    tester: discord.Member,
    user_id: int,
    nick: str,
    region: str,
    estado: str,
    duracion_seg: int,
    tier_info=None,
):
    canal_logs = await obtener_canal_privado_admin(
        guild,
        CANAL_LOGS,
        "Registro automático de atenciones y ranking de testers.",
    )

    if estado == "completado":
        conteo = stats_testers.setdefault(guild.id, {})
        conteo[tester.id] = conteo.get(tester.id, 0) + 1

    if not canal_logs:
        return

    colores = {
        "completado": discord.Color.green(),
        "afk": discord.Color.orange(),
        "cancelado": discord.Color.red(),
    }
    etiquetas = {
        "completado": f"✅ Completado (Cooldown {COOLDOWN_DIAS}d)",
        "afk": f"⏱️ AFK (Cooldown {COOLDOWN_AFK_HORAS}h)",
        "cancelado": "❌ Cancelado (Sin cooldown)",
    }

    embed = discord.Embed(
        title="Registro de Atención",
        color=colores.get(estado, discord.Color.blue()),
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(name="Tester", value=tester.mention, inline=True)
    embed.add_field(name="Jugador", value=f"<@{user_id}>", inline=True)
    embed.add_field(name="Estado", value=etiquetas.get(estado, estado), inline=True)
    embed.add_field(name="Nick MC", value=f"`{nick or 'Sin ingresar'}`", inline=True)
    embed.add_field(name="Región", value=f"`{region or 'N/A'}`", inline=True)
    embed.add_field(
        name="Duración", value=formatear_duracion(duracion_seg), inline=True
    )
    if tier_info:
        embed.add_field(name="Tier entregado", value=tier_info, inline=False)

    embed.set_footer(text=f"tester_id:{tester.id}|estado:{estado}")
    try:
        await canal_logs.send(embed=embed)
    except Exception as e:
        print(f"⚠️ Error al enviar log: {e}")


# ---------------- EMBEDS Y PANELES ----------------

def construir_embed_publico(
    guild: discord.Guild, channel_id: int, cola: dict
) -> discord.Embed:
    miembros = [
        guild.get_member(uid)
        for uid in cola["usuarios"]
        if guild.get_member(uid)
    ]
    rol_tester = obtener_rol_tester_canal(guild, channel_id)
    mod_nombre = detectar_modalidad_canal(guild, channel_id)
    titulo_mod = f" — {mod_nombre}" if mod_nombre else ""
    linea_rol = f"\n**Testers:** {rol_tester.mention}" if rol_tester else ""

    if cola["abierta"]:
        embed = discord.Embed(
            title=f"⚔️ Waitlist Abierta{titulo_mod}",
            description=f"**{len(miembros)}/{MAX_USUARIOS}** jugadores en espera{linea_rol}",
            color=discord.Color.purple(),
        )
        if miembros:
            lineas = [f"**{i + 1}.** {u.mention}" for i, u in enumerate(miembros)]
            embed.add_field(
                name="Jugadores en cola:", value="\n".join(lineas), inline=False
            )
        else:
            embed.add_field(
                name="Jugadores en cola:",
                value="Nadie en espera todavía.",
                inline=False,
            )
    else:
        embed = discord.Embed(
            title=f"🔒 Waitlist Cerrada{titulo_mod}",
            description=(
                f"La waitlist está cerrada. Espera a que un Tester la abra.{linea_rol}"
            ),
            color=discord.Color.red(),
        )
    return embed


def construir_embed_privado(
    guild: discord.Guild, info: dict
) -> discord.Embed:
    tester_mention = f"<@{info['tester_id']}>"
    user_mention = f"<@{info['user_id']}>"
    nick = info.get("nick")
    region = info.get("region")
    mod_txt = (
        detectar_modalidad_canal(guild, info["queue_id"])
        if info.get("queue_id")
        else ""
    )

    estado_datos = (
        f"**Nick MC:** `{nick}`  |  **Región:** `{region}`"
        if nick and region
        else "📝 *Pendiente: el jugador debe pulsar **Ingresar Nick y Región** abajo.*"
    )
    linea_mod = f"\n**Modalidad:** `{mod_txt}`" if mod_txt else ""

    embed = discord.Embed(
        title="⚔️ Canal Privado de Test — PvP Players",
        description=(
            f"**Tester:** {tester_mention}\n"
            f"**Jugador:** {user_mention}{linea_mod}\n"
            f"{estado_datos}\n\n"
            "🔒 *Canal exclusivo 1 a 1: solo ustedes dos pueden verlo.*\n"
            "⏰ *Tienes **5 minutos** para completar tus datos y responder antes de cerrar por AFK.*"
        ),
        color=discord.Color.purple(),
    )
    if nick:
        embed.set_thumbnail(url=f"https://mc-heads.net/body/{quote(nick)}/128")
    return embed


async def actualizar_panel_publico(
    guild: discord.Guild, channel_id: int, message=None
):
    cola = get_cola(channel_id)
    embed = construir_embed_publico(guild, channel_id, cola)
    view = PersistentQueueView()

    if message is not None:
        cola["panel_message_id"] = message.id
        try:
            await message.edit(embed=embed, view=view)
            return
        except Exception as e:
            print(f"⚠️ Error al editar panel público: {e}")

    panel_channel = guild.get_channel(channel_id)
    panel_msg_id = cola.get("panel_message_id")
    if panel_channel and panel_msg_id:
        try:
            msg = await panel_channel.fetch_message(panel_msg_id)
            await msg.edit(embed=embed, view=view)
        except Exception as e:
            print(f"⚠️ Error al actualizar panel público: {e}")


async def crear_canal_testers(guild: discord.Guild, channel_id: int):
    cola = get_cola(channel_id)
    rol_tester = obtener_rol_tester_canal(guild, channel_id)
    if not rol_tester:
        return

    if cola.get("tester_channel_id"):
        canal = guild.get_channel(cola["tester_channel_id"])
        if canal:
            await actualizar_canal_testers(guild, channel_id)
            return

    canal_original = guild.get_channel(channel_id)
    nombre_base = canal_original.name if canal_original else str(channel_id)
    nombre_limpio = "".join(
        c for c in nombre_base.lower() if c.isalnum() or c == "-"
    ).strip("-") or str(channel_id)
    nombre_canal = f"testers-{nombre_limpio}"[:100]

    canal_existente = discord.utils.get(guild.text_channels, name=nombre_canal)
    if canal_existente:
        cola["tester_channel_id"] = canal_existente.id
        cola["tester_message_id"] = None
        await actualizar_canal_testers(guild, channel_id)
        return

    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: discord.PermissionOverwrite(
            view_channel=True, send_messages=True, manage_channels=True
        ),
    }
    for r in obtener_todos_roles_tester(guild):
        overwrites[r] = discord.PermissionOverwrite(view_channel=False)
    overwrites[rol_tester] = discord.PermissionOverwrite(
        view_channel=True, send_messages=True
    )

    try:
        canal = await guild.create_text_channel(
            name=nombre_canal,
            category=canal_original.category if canal_original else None,
            overwrites=overwrites,
            reason=f"Canal de control exclusivo para {rol_tester.name}",
        )
        cola["tester_channel_id"] = canal.id
        cola["tester_message_id"] = None
        await actualizar_canal_testers(guild, channel_id)
    except Exception as e:
        print(f"❌ Error al crear canal de testers: {e}")


async def actualizar_canal_testers(guild: discord.Guild, channel_id: int):
    cola = get_cola(channel_id)
    canal_id = cola.get("tester_channel_id")
    if not canal_id:
        return

    canal = guild.get_channel(canal_id)
    if not canal:
        return

    miembros = []
    ids_validos = []
    for uid in cola["usuarios"]:
        member = guild.get_member(uid)
        if member:
            miembros.append(member)
            ids_validos.append(uid)
    cola["usuarios"] = ids_validos

    canal_original = guild.get_channel(channel_id)
    nombre = canal_original.name if canal_original else str(channel_id)
    rol_tester = obtener_rol_tester_canal(guild, channel_id)
    texto_rol = f" | Rol: **{rol_tester.name}**" if rol_tester else ""

    embed = discord.Embed(
        title=f"🛡️ Panel de Testers — #{nombre}",
        description=f"**{len(miembros)}/{MAX_USUARIOS}** jugadores esperando{texto_rol}",
        color=discord.Color.blue(),
    )

    if miembros:
        lineas = [f"**{i + 1}.** {u.mention}" for i, u in enumerate(miembros)]
        embed.add_field(
            name="Jugadores en espera:", value="\n".join(lineas), inline=False
        )
        view = AtenderView(miembros, channel_id)
    else:
        embed.add_field(
            name="Jugadores en espera:",
            value="No hay nadie esperando.",
            inline=False,
        )
        view = None

    msg_id = cola.get("tester_message_id")
    if msg_id:
        try:
            msg = await canal.fetch_message(msg_id)
            await msg.edit(embed=embed, view=view)
            return
        except Exception:
            pass

    try:
        await canal.purge(limit=10)
    except Exception:
        pass

    msg = await canal.send(embed=embed, view=view)
    cola["tester_message_id"] = msg.id


async def eliminar_canal_testers(guild: discord.Guild, channel_id: int):
    cola = get_cola(channel_id)
    canal_id = cola.get("tester_channel_id")
    canal = guild.get_channel(canal_id) if canal_id else None

    if not canal:
        canal_original = guild.get_channel(channel_id)
        if canal_original:
            nombre_limpio = "".join(
                c for c in canal_original.name.lower() if c.isalnum() or c == "-"
            ).strip("-")
            nombre_canal = f"testers-{nombre_limpio}"[:100]
            canal = discord.utils.get(guild.text_channels, name=nombre_canal)

    if canal:
        try:
            await canal.delete()
        except Exception as e:
            print(f"⚠️ Error al eliminar canal de testers: {e}")

    cola["tester_channel_id"] = None
    cola["tester_message_id"] = None


# ---------------- FORMULARIOS (MODALS) ----------------

class DatosJugadorModal(discord.ui.Modal, title="Datos para tu Test"):
    nick_input = discord.ui.TextInput(
        label="Nick de Minecraft",
        placeholder="Ej: spectre_general",
        min_length=2,
        max_length=16,
        required=True,
    )
    region_input = discord.ui.TextInput(
        label="Región (SA / NA / EU / AS)",
        placeholder="Ej: NA",
        min_length=2,
        max_length=10,
        required=True,
    )

    def __init__(self, canal: discord.TextChannel, info: dict, panel_message: discord.Message):
        super().__init__()
        self.canal = canal
        self.info = info
        self.panel_message = panel_message
        if info.get("nick"):
            self.nick_input.default = info["nick"]
        if info.get("region"):
            self.region_input.default = info["region"]

    async def on_submit(self, interaction: discord.Interaction):
        nick = limpiar_texto_topic(self.nick_input.value)
        region = limpiar_texto_topic(self.region_input.value).upper()

        if not nick or not region:
            await interaction.response.send_message(
                "❌ Escribe un Nick de Minecraft y una Región válidos.",
                ephemeral=True,
            )
            return

        self.info["nick"] = nick
        self.info["region"] = region
        atenciones_activas[self.canal.id] = self.info

        await interaction.response.defer(ephemeral=True)

        # Guardar en el topic del canal para persistencia ante reinicios
        try:
            await self.canal.edit(topic=construir_topic(self.info))
        except Exception as e:
            print(f"⚠️ No se pudo actualizar el topic del canal: {e}")

        # Actualizar embed de bienvenida con Nick, Región y skin
        try:
            nuevo_embed = construir_embed_privado(interaction.guild, self.info)
            await self.panel_message.edit(embed=nuevo_embed)
        except Exception as e:
            print(f"⚠️ No se pudo actualizar el embed privado: {e}")

        await self.canal.send(
            f"✅ {interaction.user.mention} completó el formulario:\n"
            f"**Username:** `{nick}`  |  **Region:** `{region}`"
        )
        await interaction.followup.send(
            "✅ Tus datos fueron guardados correctamente.", ephemeral=True
        )


class EntregarTierModal(discord.ui.Modal, title="Entregar Tier — PvP Players"):

    def __init__(
        self, user_id: int, nick: str, region: str, modalidad_default: str = ""
    ):
        super().__init__()
        self.user_id = user_id
        self.nick = nick
        self.region = region

        self.modalidad_input = discord.ui.TextInput(
            label="Modalidad",
            placeholder="Crystal, Sword, NetherPot, UHC, Axe, Pot, SMP, Mace, Spear Mace, DSMP",
            default=modalidad_default[:30],
            max_length=30,
            required=True,
        )
        self.tier_nuevo_input = discord.ui.TextInput(
            label="Tier Obtenido (HT1 a LT5)",
            placeholder="Ej: HT5, LT4, MT3, HT3, HT1",
            max_length=10,
            required=True,
        )
        self.tier_anterior_input = discord.ui.TextInput(
            label="Previous Rank (opcional: vacío = automático)",
            placeholder="Déjalo vacío para leerlo de la web (o escribe Unranked / LT4)",
            max_length=20,
            required=False,
        )

        self.add_item(self.modalidad_input)
        self.add_item(self.tier_nuevo_input)
        self.add_item(self.tier_anterior_input)

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        tester = interaction.user

        modalidad_raw = self.modalidad_input.value.strip()
        tier_nuevo = self.tier_nuevo_input.value.strip().upper()
        tier_ant_manual = (self.tier_anterior_input.value or "").strip()

        if tier_nuevo not in TIERS_VALIDOS:
            await interaction.response.send_message(
                f"❌ Tier inválido: **`{tier_nuevo}`**.\n"
                "Usa: `HT1`, `MT1`, `LT1` ... hasta `HT5`, `MT5`, `LT5`.",
                ephemeral=True,
            )
            return

        gamemode_id = resolver_gamemode_id(modalidad_raw)
        if not gamemode_id:
            await interaction.response.send_message(
                f"❌ Modalidad no reconocida: **`{modalidad_raw}`**.\n"
                "Usa: `Crystal`, `Sword`, `NetherPot`, `UHC`, `Axe`, `Pot`, `SMP`, `Mace`, `Spear Mace` o `DSMP`.",
                ephemeral=True,
            )
            return

        modalidad_nombre = MODOS_SUPABASE[gamemode_id]
        es_high = tier_nuevo in TIERS_HIGH_RESULTS

        await interaction.response.defer(ephemeral=True)

        # 1. Consultar rango anterior en Supabase (si el tester lo dejó en automático)
        if tier_ant_manual:
            prev_rank_legible = formatear_nombre_tier(tier_ant_manual)
        else:
            prev_code = await obtener_tier_previo_supabase(self.nick, gamemode_id)
            prev_rank_legible = formatear_nombre_tier(prev_code)

        rank_earned_legible = formatear_nombre_tier(tier_nuevo)

        # 2. Guardar o actualizar en Supabase (página web)
        web_ok, msg_web = await guardar_tier_supabase(
            nick=self.nick,
            region=self.region,
            gamemode_id=gamemode_id,
            tier_code=tier_nuevo,
        )

        # 3. Construir embed estilo MCTIERS (idéntico a la imagen)
        canal_res = buscar_canal_resultados(guild, es_high=es_high)
        miembro = guild.get_member(self.user_id)
        nombre_display = miembro.display_name if miembro else self.nick
        avatar_url = miembro.display_avatar.url if miembro else None
        skin_url = f"https://mc-heads.net/body/{quote(self.nick)}/128"

        embed_res = discord.Embed(color=discord.Color.from_rgb(255, 0, 0))
        embed_res.set_author(
            name=f"{nombre_display}'s Test Results 🏆",
            icon_url=avatar_url,
        )
        embed_res.set_thumbnail(url=skin_url)
        embed_res.add_field(name="Tester:", value=tester.mention, inline=False)
        embed_res.add_field(name="Region:", value=self.region, inline=False)
        embed_res.add_field(name="Username:", value=self.nick, inline=False)
        embed_res.add_field(name="Gamemode:", value=modalidad_nombre, inline=False)
        embed_res.add_field(
            name="Previous Rank:", value=prev_rank_legible, inline=False
        )
        embed_res.add_field(
            name="Rank Earned:", value=rank_earned_legible, inline=False
        )

        publicado = False
        if canal_res:
            try:
                msg_res = await canal_res.send(
                    content=miembro.mention if miembro else f"<@{self.user_id}>",
                    embed=embed_res,
                )
                publicado = True
                for emoji in REACCIONES_RESULTADO:
                    try:
                        await msg_res.add_reaction(emoji)
                    except Exception:
                        break
            except Exception as e:
                print(f"⚠️ Error al publicar resultado en #{canal_res.name}: {e}")

        # 4. Asignar rol de Tier en Discord si existe
        estado_rol = f"ℹ️ No existe un rol llamado `{tier_nuevo}` en el servidor."
        if miembro:
            rol_tier = discord.utils.find(
                lambda r: r.name.lower() == tier_nuevo.lower(), guild.roles
            )
            if rol_tier:
                if (
                    guild.me.guild_permissions.manage_roles
                    and rol_tier.position < guild.me.top_role.position
                ):
                    try:
                        await miembro.add_roles(
                            rol_tier,
                            reason=f"Tier {tier_nuevo} entregado por {tester.name}",
                        )
                        estado_rol = f"✅ Rol {rol_tier.mention} asignado."
                    except Exception as e:
                        estado_rol = f"⚠️ No se pudo dar el rol: {e}"
                else:
                    estado_rol = (
                        f"⚠️ El bot necesita **Gestionar roles** y estar encima de `{rol_tier.name}`."
                    )

        resumen_tier = f"{modalidad_nombre}: `{prev_rank_legible}` → **`{rank_earned_legible}`** ({tier_nuevo})"
        info_activa = atenciones_activas.get(interaction.channel.id)
        if info_activa:
            info_activa["tier_entregado"] = resumen_tier

        estado_web_chat = " *(actualizado en la web)*" if web_ok else ""
        await interaction.channel.send(
            f"🏆 **Tier entregado:** {resumen_tier} para **`{self.nick}`**{estado_web_chat}.\n"
            "Cuando terminen, presiona **Cerrar Atención**."
        )

        aviso_pub = (
            f"✅ Resultado publicado en {canal_res.mention}."
            if publicado
            else "⚠️ No encontré un canal con `results` o `high-results` en el nombre."
        )
        await interaction.followup.send(
            f"{aviso_pub}\n{msg_web}\n{estado_rol}", ephemeral=True
        )


# ---------------- VISTAS Y BOTONES ----------------

class PersistentQueueView(discord.ui.View):

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Abrir Queue",
        style=discord.ButtonStyle.secondary,
        custom_id="pvp_abrir",
    )
    async def abrir_queue(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        channel_id = interaction.channel.id
        rol_req = obtener_rol_tester_canal(interaction.guild, channel_id)
        if not rol_req:
            await interaction.response.send_message(
                "❌ Este canal no tiene un rol de Tester asignado. "
                "Un admin debe usar `!settester @RolTester`.",
                ephemeral=True,
            )
            return
        if rol_req not in interaction.user.roles:
            await interaction.response.send_message(
                f"❌ Solo usuarios con el rol **{rol_req.name}** pueden abrir esta waitlist.",
                ephemeral=True,
            )
            return

        cola = get_cola(channel_id)
        cola["abierta"] = True
        cola["usuarios"] = []
        cola["panel_message_id"] = interaction.message.id

        await interaction.response.defer(ephemeral=True)
        await actualizar_panel_publico(
            interaction.guild, channel_id, interaction.message
        )
        await crear_canal_testers(interaction.guild, channel_id)
        await interaction.followup.send("✅ Waitlist abierta.", ephemeral=True)

    @discord.ui.button(
        label="Cerrar Queue",
        style=discord.ButtonStyle.secondary,
        custom_id="pvp_cerrar",
    )
    async def cerrar_queue(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        channel_id = interaction.channel.id
        rol_req = obtener_rol_tester_canal(interaction.guild, channel_id)
        es_admin = interaction.user.guild_permissions.administrator
        if not es_admin and (not rol_req or rol_req not in interaction.user.roles):
            nombre = rol_req.name if rol_req else "Tester asignado"
            await interaction.response.send_message(
                f"❌ Solo **{nombre}** puede cerrar esta waitlist.",
                ephemeral=True,
            )
            return

        cola = get_cola(channel_id)
        cola["abierta"] = False
        cola["usuarios"] = []
        cola["panel_message_id"] = interaction.message.id

        await interaction.response.defer(ephemeral=True)
        await actualizar_panel_publico(
            interaction.guild, channel_id, interaction.message
        )
        await eliminar_canal_testers(interaction.guild, channel_id)
        await interaction.followup.send("✅ Waitlist cerrada.", ephemeral=True)

    @discord.ui.button(
        label="Unirse a la Waitlist",
        style=discord.ButtonStyle.success,
        custom_id="pvp_unirse",
    )
    async def unirse_waitlist(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        channel_id = interaction.channel.id
        cola = get_cola(channel_id)
        cola["panel_message_id"] = interaction.message.id
        user = interaction.user

        if not cola["abierta"]:
            await interaction.response.send_message(
                "❌ La waitlist está cerrada.", ephemeral=True
            )
            return

        for ch_id, info in list(atenciones_activas.items()):
            if info["user_id"] == user.id:
                canal_activo = interaction.guild.get_channel(ch_id)
                if canal_activo:
                    await interaction.response.send_message(
                        f"⚠️ Ya tienes una atención abierta en {canal_activo.mention}.",
                        ephemeral=True,
                    )
                    return
                else:
                    atenciones_activas.pop(ch_id, None)

        expira = obtener_cooldown_activo(channel_id, user.id)
        if expira:
            await interaction.response.send_message(
                "⏳ Tienes un cooldown activo de 3 días en esta modalidad.\n"
                f"Podrás volver a entrar **<t:{expira}:R>** (<t:{expira}:f>).",
                ephemeral=True,
            )
            return

        if user.id in cola["usuarios"]:
            await interaction.response.send_message(
                "✅ Ya estás en la waitlist.", ephemeral=True
            )
            return

        if len(cola["usuarios"]) >= MAX_USUARIOS:
            await interaction.response.send_message(
                f"❌ Waitlist llena (máx {MAX_USUARIOS}).", ephemeral=True
            )
            return

        cola["usuarios"].append(user.id)
        posicion = len(cola["usuarios"])

        await interaction.response.defer(ephemeral=True)
        await actualizar_panel_publico(
            interaction.guild, channel_id, interaction.message
        )
        await actualizar_canal_testers(interaction.guild, channel_id)
        await interaction.followup.send(
            f"✅ Te uniste a la waitlist en la posición **#{posicion}**.\n"
            "Cuando un Tester te atienda, se abrirá tu canal privado para ingresar tu Nick y Región.",
            ephemeral=True,
        )

    @discord.ui.button(
        label="Salir",
        style=discord.ButtonStyle.danger,
        custom_id="pvp_salir",
    )
    async def salir_waitlist(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        channel_id = interaction.channel.id
        cola = get_cola(channel_id)
        cola["panel_message_id"] = interaction.message.id
        user = interaction.user

        if user.id not in cola["usuarios"]:
            await interaction.response.send_message(
                "❌ No estás en la waitlist.", ephemeral=True
            )
            return

        cola["usuarios"].remove(user.id)
        await interaction.response.defer(ephemeral=True)
        await actualizar_panel_publico(
            interaction.guild, channel_id, interaction.message
        )
        await actualizar_canal_testers(interaction.guild, channel_id)
        await interaction.followup.send("✅ Saliste de la waitlist.", ephemeral=True)


class AtenderButton(discord.ui.Button):

    def __init__(self, user: discord.Member, channel_id: int):
        super().__init__(
            label=f"Atender a {user.display_name[:15]}",
            style=discord.ButtonStyle.primary,
            custom_id=f"pvp_atender_{channel_id}_{user.id}",
        )
        self.channel_id = channel_id
        self.user_id = user.id

    async def callback(self, interaction: discord.Interaction):
        guild = interaction.guild
        tester = interaction.user

        rol_req = obtener_rol_tester_canal(guild, self.channel_id)
        if not rol_req or rol_req not in tester.roles:
            nombre = rol_req.name if rol_req else "Tester asignado"
            await interaction.response.send_message(
                f"❌ Solo usuarios con el rol **{nombre}** pueden atender esta waitlist.",
                ephemeral=True,
            )
            return

        if tester.id == self.user_id:
            await interaction.response.send_message(
                "❌ No puedes atenderte a ti mismo. Deja que otro tester te evalúe.",
                ephemeral=True,
            )
            return

        if LIMITAR_TESTER_A_UNO and tester.id in testers_ocupados:
            ch_ocupado = guild.get_channel(testers_ocupados[tester.id])
            if ch_ocupado:
                await interaction.response.send_message(
                    f"⚠️ Ya estás atendiendo en {ch_ocupado.mention}. "
                    "Ciérralo antes de tomar a otro jugador.",
                    ephemeral=True,
                )
                return
            else:
                testers_ocupados.pop(tester.id, None)

        cola = get_cola(self.channel_id)
        if self.user_id not in cola["usuarios"]:
            await interaction.response.send_message(
                "⚠️ Este jugador ya fue atendido o salió de la waitlist.",
                ephemeral=True,
            )
            await actualizar_canal_testers(guild, self.channel_id)
            return

        cola["usuarios"].remove(self.user_id)
        await interaction.response.defer(ephemeral=True)

        usuario = guild.get_member(self.user_id)
        if not usuario:
            await actualizar_panel_publico(guild, self.channel_id)
            await actualizar_canal_testers(guild, self.channel_id)
            await interaction.followup.send(
                "❌ El usuario salió del servidor. Se limpió de la cola.",
                ephemeral=True,
            )
            return

        inicio = int(time.time())

        # Privacidad 1 a 1 estricta: bloquea @everyone y TODOS los roles de Tester
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(
                view_channel=False, send_messages=False
            ),
            guild.me: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                manage_channels=True,
                read_message_history=True,
            ),
        }
        for r in obtener_todos_roles_tester(guild):
            overwrites[r] = discord.PermissionOverwrite(
                view_channel=False, send_messages=False
            )
        overwrites[rol_req] = discord.PermissionOverwrite(
            view_channel=False, send_messages=False
        )
        overwrites[tester] = discord.PermissionOverwrite(
            view_channel=True, send_messages=True, read_message_history=True
        )
        overwrites[usuario] = discord.PermissionOverwrite(
            view_channel=True, send_messages=True, read_message_history=True
        )

        categoria = await obtener_o_crear_categoria(guild, CATEGORIA_ATENCIONES)

        try:
            nombre_seguro = "".join(
                c for c in usuario.name.lower() if c.isalnum() or c == "-"
            )[:15] or str(usuario.id)

            info = {
                "user_id": usuario.id,
                "queue_id": self.channel_id,
                "tester_id": tester.id,
                "nick": "",
                "region": "",
                "start": inicio,
                "tier_entregado": None,
                "welcome_msg_id": None,
            }

            canal = await guild.create_text_channel(
                name=f"test-{nombre_seguro}",
                category=categoria,
                overwrites=overwrites,
                topic=construir_topic(info),
                reason=f"Test privado 1 a 1: {tester.name} atendiendo a {usuario.name}",
            )

            atenciones_activas[canal.id] = info
            testers_ocupados[tester.id] = canal.id

            await registrar_cooldown(
                guild, self.channel_id, usuario.id, COOLDOWN_SEGUNDOS
            )

            embed = construir_embed_privado(guild, info)
            msg_bienvenida = await canal.send(
                content=f"{usuario.mention} {tester.mention}",
                embed=embed,
                view=AtencionControlView(),
            )
            info["welcome_msg_id"] = msg_bienvenida.id

            dm_ok = True
            try:
                await usuario.send(
                    f"⚔️ **¡Es tu turno en {guild.name}!**\n"
                    f"El tester **{tester.display_name}** ya abrió tu canal privado: {canal.mention}\n"
                    "Entra y pulsa **Ingresar Nick y Región** (tienes 5 minutos)."
                )
            except Exception:
                dm_ok = False

            await actualizar_panel_publico(guild, self.channel_id)
            await actualizar_canal_testers(guild, self.channel_id)

            aviso_dm = (
                "📩 Aviso enviado por MD."
                if dm_ok
                else "ℹ️ El jugador tiene los MD cerrados (ya fue mencionado en el canal)."
            )
            await interaction.followup.send(
                f"✅ Canal 1 a 1 creado: {canal.mention}\n{aviso_dm}",
                ephemeral=True,
            )

        except Exception as e:
            if self.user_id not in cola["usuarios"]:
                cola["usuarios"].insert(0, self.user_id)
            print(f"❌ Error al crear canal privado: {e}")
            await interaction.followup.send(
                f"❌ Error al crear canal: {e}", ephemeral=True
            )


class AtenderView(discord.ui.View):

    def __init__(self, usuarios, channel_id: int):
        super().__init__(timeout=None)
        for u in usuarios:
            self.add_item(AtenderButton(u, channel_id))


class AtencionControlView(discord.ui.View):

    def __init__(self):
        super().__init__(timeout=None)

    def _obtener_info_canal(self, canal: discord.TextChannel) -> dict:
        if canal.id in atenciones_activas:
            return atenciones_activas[canal.id]
        parsed = parsear_topic(canal.topic)
        info = {
            "tester_id": int(parsed["tester"]) if "tester" in parsed else None,
            "user_id": int(parsed["user"]) if "user" in parsed else None,
            "queue_id": int(parsed["queue"]) if "queue" in parsed else None,
            "nick": parsed.get("nick", ""),
            "region": parsed.get("region", ""),
            "start": int(parsed.get("start", time.time())),
            "tier_entregado": None,
            "welcome_msg_id": None,
        }
        atenciones_activas[canal.id] = info
        return info

    def _verificar_permiso_tester(
        self, interaction: discord.Interaction, info: dict
    ):
        if interaction.user.guild_permissions.administrator:
            return None
        if info.get("tester_id") and interaction.user.id == info["tester_id"]:
            return None
        return "❌ Solo el Tester que abrió este canal (o un Admin) puede usar estos controles."

    async def _finalizar_canal(
        self,
        interaction: discord.Interaction,
        estado: str,
        mensaje_cierre: str,
    ):
        canal = interaction.channel
        info = self._obtener_info_canal(canal)

        error = self._verificar_permiso_tester(interaction, info)
        if error:
            await interaction.response.send_message(error, ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)

        user_id = info.get("user_id")
        queue_id = info.get("queue_id")
        tester_id = info.get("tester_id")

        if user_id and queue_id:
            if estado == "cancelado":
                await borrar_cooldown(interaction.guild, queue_id, user_id)
            elif estado == "afk":
                await registrar_cooldown(
                    interaction.guild,
                    queue_id,
                    user_id,
                    COOLDOWN_AFK_SEGUNDOS,
                )

        duracion = int(time.time()) - int(info.get("start", time.time()))
        if user_id:
            await registrar_log_test(
                guild=interaction.guild,
                tester=interaction.user,
                user_id=user_id,
                nick=info.get("nick", ""),
                region=info.get("region", ""),
                estado=estado,
                duracion_seg=duracion,
                tier_info=info.get("tier_entregado"),
            )

        atenciones_activas.pop(canal.id, None)
        if tester_id and testers_ocupados.get(tester_id) == canal.id:
            testers_ocupados.pop(tester_id, None)

        await canal.send(mensaje_cierre)
        await asyncio.sleep(2)
        await canal.delete(reason=f"Atención cerrada ({estado})")

    # Fila 0: Botón para el JUGADOR (abre el formulario de Nick y Región)
    @discord.ui.button(
        label="Ingresar Nick y Región",
        emoji="📝",
        style=discord.ButtonStyle.success,
        custom_id="pvp_datos_jugador",
        row=0,
    )
    async def ingresar_datos(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        info = self._obtener_info_canal(interaction.channel)
        es_admin = interaction.user.guild_permissions.administrator
        if not es_admin and interaction.user.id != info.get("user_id"):
            await interaction.response.send_message(
                "❌ Este formulario es solo para el jugador que será testeado.",
                ephemeral=True,
            )
            return

        await interaction.response.send_modal(
            DatosJugadorModal(interaction.channel, info, interaction.message)
        )

    # Fila 1: Controles exclusivos del TESTER
    @discord.ui.button(
        label="Entregar Tier",
        emoji="🏆",
        style=discord.ButtonStyle.primary,
        custom_id="pvp_entregar_tier",
        row=1,
    )
    async def entregar_tier(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        info = self._obtener_info_canal(interaction.channel)
        error = self._verificar_permiso_tester(interaction, info)
        if error:
            await interaction.response.send_message(error, ephemeral=True)
            return
        if not info.get("user_id"):
            await interaction.response.send_message(
                "❌ No se encontraron los datos del canal.", ephemeral=True
            )
            return
        if not info.get("nick") or not info.get("region"):
            await interaction.response.send_message(
                "⚠️ El jugador todavía no completó su formulario.\n"
                "Pídele que pulse el botón verde **📝 Ingresar Nick y Región** primero.",
                ephemeral=True,
            )
            return

        modalidad_auto = (
            detectar_modalidad_canal(interaction.guild, info["queue_id"])
            if info.get("queue_id")
            else ""
        )

        await interaction.response.send_modal(
            EntregarTierModal(
                user_id=info["user_id"],
                nick=info["nick"],
                region=info["region"],
                modalidad_default=modalidad_auto,
            )
        )

    @discord.ui.button(
        label="Cerrar Atención",
        emoji="✅",
        style=discord.ButtonStyle.secondary,
        custom_id="pvp_cerrar_ok",
        row=1,
    )
    async def cerrar_ok(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await self._finalizar_canal(
            interaction,
            estado="completado",
            mensaje_cierre=(
                f"✅ Test completado (cooldown de **{COOLDOWN_DIAS} días** activo). "
                "Cerrando canal..."
            ),
        )

    @discord.ui.button(
        label="Marcar AFK",
        emoji="⏱️",
        style=discord.ButtonStyle.secondary,
        custom_id="pvp_marcar_afk",
        row=1,
    )
    async def marcar_afk(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await self._finalizar_canal(
            interaction,
            estado="afk",
            mensaje_cierre=(
                f"⏱️ Jugador marcado como **AFK** (cooldown reducido a "
                f"**{COOLDOWN_AFK_HORAS} horas**). Cerrando canal..."
            ),
        )

    @discord.ui.button(
        label="Cancelar (sin cooldown)",
        emoji="❌",
        style=discord.ButtonStyle.danger,
        custom_id="pvp_cancelar_cd",
        row=1,
    )
    async def cancelar_sin_cd(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await self._finalizar_canal(
            interaction,
            estado="cancelado",
            mensaje_cierre=(
                "❌ Atención cancelada **sin aplicar cooldown**. Cerrando canal..."
            ),
        )


# ---------------- EVENTOS Y COMANDOS ----------------

@bot.event
async def on_ready():
    global inicializado
    print(f"✅ Bot conectado: {bot.user}")
    if not inicializado:
        bot.add_view(PersistentQueueView())
        bot.add_view(AtencionControlView())
        for guild in bot.guilds:
            await cargar_y_limpiar_db(guild)
            await cargar_ranking_testers(guild)
            await reconstruir_atenciones_activas(guild)
        inicializado = True
        print(
            f"🔘 Listo | Cooldowns: {len(cooldowns)} "
            f"| Canales con rol guardado: {len(roles_por_canal)} "
            f"| Atenciones activas: {len(atenciones_activas)}"
        )


@bot.event
async def on_guild_channel_delete(channel):
    info = atenciones_activas.pop(channel.id, None)
    if info:
        t_id = info.get("tester_id")
        if t_id and testers_ocupados.get(t_id) == channel.id:
            testers_ocupados.pop(t_id, None)


@bot.command()
async def instalarwaitlists(ctx):
    """Coloca automáticamente el panel en todos los canales de waitlist."""
    if not ctx.author.guild_permissions.administrator:
        await ctx.send("❌ Solo Administradores pueden usar este comando.")
        return

    instalados = []
    sin_rol = []

    for canal in ctx.guild.text_channels:
        nombre_norm = canal.name.lower()
        if "waitlist" not in nombre_norm and "𝑤𝑎𝑖𝑡𝑙𝑖𝑠𝑡" not in nombre_norm:
            continue
        if nombre_norm.startswith("testers-"):
            continue

        rol = obtener_rol_tester_canal(ctx.guild, canal.id)
        if rol:
            await guardar_rol_canal(ctx.guild, canal.id, rol.id)
        else:
            sin_rol.append(canal.mention)

        cola = get_cola(canal.id)
        embed = construir_embed_publico(ctx.guild, canal.id, cola)
        try:
            msg = await canal.send(embed=embed, view=PersistentQueueView())
            cola["panel_message_id"] = msg.id
            instalados.append(
                f"{canal.mention} → {rol.mention if rol else '⚠️ Sin rol'}"
            )
            await asyncio.sleep(0.5)
        except Exception as e:
            print(f"⚠️ No se pudo enviar panel en {canal.name}: {e}")

    if not instalados:
        await ctx.send("❌ No encontré canales con `waitlist` en el nombre.")
        return

    resumen = "\n".join(instalados)
    extra = (
        "\n\n⚠️ En los canales marcados sin rol, entra y usa `!settester @RolTester`."
        if sin_rol
        else ""
    )
    await ctx.send(f"✅ **Waitlists instaladas:**\n{resumen}{extra}")


@bot.command()
async def panel(ctx, rol_tester: discord.Role = None):
    es_staff = (
        ctx.author.guild_permissions.administrator
        or ctx.author.guild_permissions.manage_channels
    )
    if not es_staff:
        await ctx.send("❌ Solo Administradores pueden crear paneles.")
        return

    if rol_tester is not None:
        await guardar_rol_canal(ctx.guild, ctx.channel.id, rol_tester.id)
    else:
        rol_tester = obtener_rol_tester_canal(ctx.guild, ctx.channel.id)
        if not rol_tester:
            await ctx.send(
                "❌ Menciona el rol de tester para este canal.\n"
                "Ejemplo: `!panel @Tester UHC`"
            )
            return

    cola = get_cola(ctx.channel.id)
    embed = construir_embed_publico(ctx.guild, ctx.channel.id, cola)
    msg = await ctx.send(embed=embed, view=PersistentQueueView())
    cola["panel_message_id"] = msg.id


@bot.command()
async def settester(ctx, rol_tester: discord.Role):
    es_staff = (
        ctx.author.guild_permissions.administrator
        or ctx.author.guild_permissions.manage_channels
    )
    if not es_staff:
        await ctx.send("❌ Solo Administradores pueden cambiar el rol de Tester.")
        return

    await guardar_rol_canal(ctx.guild, ctx.channel.id, rol_tester.id)
    await actualizar_panel_publico(ctx.guild, ctx.channel.id)
    await ctx.send(
        f"✅ Ahora solo {rol_tester.mention} puede controlar la waitlist de este canal."
    )


@bot.command()
async def cooldown(ctx, miembro: discord.Member = None):
    objetivo = miembro or ctx.author
    expira = obtener_cooldown_activo(ctx.channel.id, objetivo.id)
    if expira:
        await ctx.send(
            f"⏳ {objetivo.mention} tiene cooldown activo en este canal.\n"
            f"Podrá volver a entrar **<t:{expira}:R>** (<t:{expira}:f>)."
        )
    else:
        await ctx.send(
            f"✅ {objetivo.mention} no tiene cooldown en este canal."
        )


@bot.command()
async def quitarcooldown(ctx, miembro: discord.Member):
    es_admin = ctx.author.guild_permissions.administrator
    if not es_admin and not es_tester_de_canal(ctx.author, ctx.channel.id):
        rol_req = obtener_rol_tester_canal(ctx.guild, ctx.channel.id)
        nombre = rol_req.name if rol_req else "Tester asignado"
        await ctx.send(
            f"❌ Solo **{nombre}** o Administradores pueden quitar cooldowns aquí."
        )
        return
    await borrar_cooldown(ctx.guild, ctx.channel.id, miembro.id)
    await ctx.send(
        f"✅ Se eliminó el cooldown de {miembro.mention} en este canal."
    )


@bot.command(name="top-testers", aliases=["toptesters"])
async def top_testers(ctx):
    conteo = stats_testers.get(ctx.guild.id, {})
    if not conteo:
        await ctx.send(
            "📊 Todavía no hay tests completados registrados en `#logs-tests`."
        )
        return

    ordenados = sorted(conteo.items(), key=lambda x: x[1], reverse=True)[:10]
    medallas = ["🥇", "🥈", "🥉"]
    lineas = []
    for idx, (t_id, total) in enumerate(ordenados):
        prefijo = medallas[idx] if idx < 3 else f"**#{idx + 1}**"
        lineas.append(f"{prefijo} <@{t_id}> — **{total}** tests")

    embed = discord.Embed(
        title="🏆 Top Testers — PvP Players",
        description="\n".join(lineas),
        color=discord.Color.gold(),
    )
    await ctx.send(embed=embed)


@bot.command()
async def debug(ctx):
    rol_tester = obtener_rol_tester_canal(ctx.guild, ctx.channel.id)
    canal_res = buscar_canal_resultados(ctx.guild, es_high=False)
    canal_high = buscar_canal_resultados(ctx.guild, es_high=True)
    perms = ctx.guild.me.guild_permissions
    mod_detectada = detectar_modalidad_canal(ctx.guild, ctx.channel.id)

    embed = discord.Embed(
        title="🔧 Debug — bot-PvPPlayers", color=discord.Color.purple()
    )
    embed.add_field(
        name="Rol Tester de este canal",
        value=(
            f"✅ {rol_tester.mention}"
            if rol_tester
            else "❌ Sin asignar (usa `!settester @RolTester`)"
        ),
    )
    embed.add_field(
        name="Modalidad detectada",
        value=f"✅ {mod_detectada}" if mod_detectada else "⚠️ Manual en formulario",
    )
    embed.add_field(
        name="Canal results",
        value=f"✅ {canal_res.mention}" if canal_res else "❌ No encontrado",
    )
    embed.add_field(
        name="Canal high-results",
        value=f"✅ {canal_high.mention}" if canal_high else "❌ No encontrado",
    )
    embed.add_field(
        name="Conexión Supabase",
        value="✅ Clave configurada" if SUPABASE_KEY else "❌ Falta `SUPABASE_KEY` en Render",
    )
    embed.add_field(
        name="Permisos Bot",
        value=(
            f"Canales: {'✅' if perms.manage_channels else '❌'} | "
            f"Roles: {'✅' if perms.manage_roles else '❌'} | "
            f"Reacciones: {'✅' if perms.add_reactions else '⚠️'}"
        ),
    )
    await ctx.send(embed=embed)


keep_alive()
bot.run(os.environ["DISCORD_TOKEN"])
