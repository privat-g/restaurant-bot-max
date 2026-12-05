import asyncio
import aiohttp
from maxapi import Bot, Dispatcher, F
from maxapi.types import MessageCreated

bot = Bot('f9LHodD0cOKtVnQJztJ672sB3uL4yKVMY-NuwVEp-b5KTP-jijqzQxmWpNdymRR_hFSQLjHsJaHKGIefEMMK')
dp = Dispatcher()

@dp.message_created(F.message.body.text)
async def echo(event: MessageCreated):
    text = event.message.body.text

    sender = event.message.sender
    print(f"[ВХОДЯЩЕЕ] {sender.first_name} {sender.last_name}: {text}")

    async with aiohttp.ClientSession() as session:
        async with session.post(
            "http://localhost:11434/api/generate",
            json={"model": "qwen2.5:7b", "prompt": text, "stream": False},
        ) as resp:
            data = await resp.json()

            answer = data["response"]
            print(f"[ОТВЕТ OLLAMA] {answer}")

    await event.message.answer(data["response"])

async def main():
    await dp.start_polling(bot)

if __name__ == '__main__':
    asyncio.run(main())