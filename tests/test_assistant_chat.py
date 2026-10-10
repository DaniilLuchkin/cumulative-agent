import asyncio
import unittest

from cumulative_agent.assistant_chat import clean
from cumulative_agent.domain import Completion, TaskCreate
from cumulative_agent.service import Service
from test_system import settings


class FakeRouter:
    api_key='test-key'

    def __init__(self):self.calls=[]

    async def complete(self,model,prompt,output_limit,timeout,system_prompt=None):
        self.calls.append((model.id,prompt,output_limit,system_prompt))
        return Completion(text='Ответ Luna',input_tokens=12,output_tokens=3,cost=.000003)


class AssistantChatTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.router=FakeRouter()
        self.service=Service(settings(),providers={'openrouter':self.router})

    async def asyncTearDown(self):
        await self.service.stop()

    async def test_openrouter_fallback_uses_luna_and_bounded_context(self):
        chat=self.service.assistant_chat
        self.service.tasks.create(TaskCreate(title='Контрольная задача',status='inbox'))
        row=chat.send('Привет'+'\u200b')
        answer,provider=await chat._answer(row)
        self.assertEqual((answer.text,provider),('Ответ Luna','openrouter'))
        self.assertEqual(self.router.calls[0][0],'openai/gpt-6-luna')
        self.assertNotIn('\u200b',self.router.calls[0][1])
        self.assertIn('Контрольная задача',self.router.calls[0][1])
        self.assertLessEqual(len(self.router.calls[0][1]),20000)

    def test_invisible_unicode_cleaner_preserves_regular_cyrillic(self):
        self.assertEqual(clean('При\u200bвет\ufeff, мир!'),'Привет, мир!')
        self.assertEqual(clean('👩\u200d💻'), '👩\u200d💻')

    async def test_telegram_reply_is_persisted_and_delivered_once(self):
        sent=[]
        async def send(owner,text):sent.append((owner,text))
        self.service.telegram.enabled=True
        self.service.telegram.send=send
        chat=self.service.assistant_chat
        chat.start()
        row=chat.send('Привет',source='telegram',owner_id=123,client_key='telegram:test-123')
        for _ in range(100):
            if sent:break
            await asyncio.sleep(.01)
        self.assertEqual(sent,[(123,'Ответ Luna')])
        self.assertEqual(chat.messages()[1]['reply_to'],row['id'])
        await chat._deliver()
        self.assertEqual(len(sent),1)
