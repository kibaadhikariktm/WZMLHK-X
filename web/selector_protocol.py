"""Private, length-framed JSON between the bot and its existing web child."""
import asyncio
import json
import struct

REQUEST_LIMIT = 2 * 1024**2
RESPONSE_LIMIT = 32 * 1024**2


async def receive(reader, limit):
    size, = struct.unpack('!I', await reader.readexactly(4))
    if not 0 < size <= limit:
        raise ValueError('Selector request is too large.')
    return json.loads(await reader.readexactly(size))


async def send(writer, obj, limit):
    data = json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode()
    if len(data) > limit:
        raise ValueError('Selector file list is too large.')
    writer.write(struct.pack('!I', len(data)))
    writer.write(data)
    await writer.drain()


async def request(socket, obj):
    async with asyncio.timeout(45):
        reader, writer = await asyncio.open_unix_connection(socket)
        try:
            await send(writer, obj, REQUEST_LIMIT)
            return await receive(reader, RESPONSE_LIMIT)
        finally:
            writer.close()
            await writer.wait_closed()
