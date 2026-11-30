# -*- coding: utf-8 -*-

import os
import re
import sys
import validators

from telegram import Update, Message, MessageEntity, InputMediaVideo, InputMediaDocument
from telegram.constants import ChatType
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters

from lib.lock import FileLock
from lib.logger import logger
from lib.utils import Session
from lib.unshort import expand_urls_in_text
from lib.richtext import RichText
from lib import version
from twitterclient.twitterclient import TwitterClient

MEDIA_GROUP_MAX_ITEMS = 10          # Telegram media group limit
MEDIA_GROUP_MAX_SIZE = 50 * 1024**2  # Telegram bot API upload limit
# Telegram answers only after it has processed the whole group, the default read timeout of 5s is too short
MEDIA_GROUP_TIMEOUT = 600

_url_prefixes = (r'https://(?:www\.|mobile\.|m\.)?twitter\.com/', r'https://x\.com/')


def to_message_entities(rich_text: RichText) -> list[MessageEntity] | None:
    entities = [MessageEntity(type=entity_type, offset=offset, length=length, url=url or None)
                for entity_type, offset, length, url in rich_text.to_utf16_entities()]

    return entities or None


class TelegramBot(object):
    def __init__(self, ):
        self.webhook_lock = FileLock('/tmp/twigram.lock')
        self.logger = logger
        self.application = Application.builder().token(self.get_token()).build()
        self.debug = os.environ.get('DEBUG', False) in {'True', 'true', 'TRUE', '1'}
        self.quote = os.environ.get('QUOTE', False) in {'True', 'true', 'TRUE', '1'}
        self.client = TwitterClient(debug=self.debug)
        self.url_pattern = re.compile('|'.join(_url_prefixes))
        self.session = Session()
        self.set_bot_handler()

        self.webhook_enabled = False
        self.webhook_success = None
        self.webhook_url = None

    async def poll(self):
        interval_default = 30.0
        _interval = os.environ.get('INTERVAL', interval_default)
        try:
            interval = float(_interval)
        except ValueError:
            interval = interval_default
            self.logger.warning('INTERVAL is not a number, use default value %s', interval)

        await self.application.updater.start_polling(allowed_updates=Update.MESSAGE, poll_interval=interval)

    async def web(self, url):
        self.logger.info('Setting webhook: %s', url)
        self.webhook_url = url

        # Check if webhook is already configured, avoid API response 429 Too Many Requests
        # See https://core.telegram.org/bots/api#setwebhook
        webhook_info = await self.application.bot.get_webhook_info()
        if webhook_info:
            if webhook_info.url == url:
                self.logger.info('Webhook already configured.')
                self.webhook_success = True
                return

        lock_acquired = self.webhook_lock.acquire()
        if lock_acquired:
            try:
                result = await self.application.bot.set_webhook(url=url, allowed_updates=Update.MESSAGE)

                if result:
                    self.logger.info('Webhook setup OK, URL: %s', url)
                    self.webhook_success = True
                else:
                    self.logger.info('Webhook setup FAILED, URL: %s', url)
                    self.webhook_success = False
                    raise Exception('Webhook setup failed.')
            except Exception:
                self.webhook_success = False
                raise
            finally:
                self.webhook_lock.release()
        else:
            self.logger.info('Acquire lock failed, other process is setting webhook.')
            return

    async def run(self):
        self.logger.info(f'Starting bot')
        if os.environ.get('WEB_URL_ENABLE') in {'True', 'true', 'TRUE', '1'}:
            self.webhook_enabled = True
            web_url = os.environ.get('WEB_URL')
            webhook_url = '{}/twigram/{}/down'.format(web_url, self.get_token())
            self.logger.info(f'Starting bot in webhook mode with url: {web_url}/twigram/TOKEN/down')
            await self.web(webhook_url)
        else:
            self.webhook_enabled = False
            self.logger.info('Starting bot in polling mode')
            await self.poll()

    def masked_webhook_url(self) -> str:
        if not self.webhook_url:
            return self.webhook_url

        return self.webhook_url.replace(self.get_token(), '***')

    async def task(self, request):
        msg = await request.get_json()
        self.logger.info('Message received: %s', msg)

        await self.application.update_queue.put(Update.de_json(msg, self.application.bot))
        self.logger.info('Queue added.')

    def get_token(self) -> str:
        token = os.environ.get('TOKEN', None)
        if not token:
            self.logger.fatal('Can\'t find bot token in environment variable "%s"\n'
                              'TOKEN is not setting.', token)
            sys.exit(1)

        return token

    def set_bot_handler(self):
        self.application.add_handler(CommandHandler('start', self.help))
        self.application.add_handler(CommandHandler('help', self.help))
        self.application.add_handler(CommandHandler('down', self.download))
        self.application.add_handler(CommandHandler('download', self.download))
        self.application.add_handler(MessageHandler((filters.TEXT | filters.CAPTION) & ~filters.COMMAND, self.download))
        self.application.add_error_handler(self.error_handler)

    async def help(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """
        Send a message when the command /help is issued.
        """
        text = '\n'.join(version.message)
        escaped_text = re.sub(r'[_*`[]', r'\\\g<0>', text)
        self.logger.info(escaped_text)

        await update.message.reply_markdown(escaped_text, do_quote=self.quote)

    async def download(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        urls = await self.get_urls(update.message)
        if not urls:
            is_group_chat = update.effective_chat and update.effective_chat.type in (
                ChatType.GROUP, ChatType.SUPERGROUP
            )
            if is_group_chat and not self.is_bot_mentioned(update.message, context):
                return
            await self.reply_text(update, "Can't find any Twitter url in your message.")
            return
        for url in urls[:10]:   # limit to 10 urls
            await self.download_twitter(update, url)

    async def download_twitter(self, update: Update, url: str):
        images_path, videos_path = [], []
        try:
            images_path, videos_path, text = await self.client.download(url)
            text = expand_urls_in_text(text)
            if len(images_path) + len(videos_path) > 0:
                await self.send_media(update=update, images_path=images_path, videos_path=videos_path, text=text)
            elif text:
                await self.reply_text(update, text)
            else:
                await self.reply_text(update, 'Download failed.')
        except Exception:
            self.logger.exception('Download %s failed', url)
            await self.reply_error(update, f'Download failed: {url}')
        finally:
            self.client.remove_files(images_path + videos_path)

    async def reply_error(self, update: Update, text: str):
        # the failure may come from Telegram itself, don't let the reply raise again
        try:
            await self.reply_text(update, text)
        except Exception:
            self.logger.exception('Failed to send error message')

    async def error_handler(self, update: object, context: ContextTypes.DEFAULT_TYPE):
        self.logger.error('Failed to handle update: %s', update, exc_info=context.error)
        if isinstance(update, Update):
            await self.reply_error(update, 'Something went wrong, please try again later.')

    async def reply_text(self, update: Update, text: str | RichText):
        quote = self.quote
        # Telegram counts the 4096 limit and entity offsets in UTF-16 units
        for text_part in RichText.coerce(text).split(4096):
            await update.message.reply_text(text_part.text, entities=to_message_entities(text_part),
                                            do_quote=quote, disable_web_page_preview=True)
            quote = False

    @staticmethod
    def is_bot_mentioned(message: Message, context: ContextTypes.DEFAULT_TYPE) -> bool:
        bot_username = context.bot.username
        if not bot_username:
            return False

        mention = f'@{bot_username}'.casefold()
        entity_types = [MessageEntity.MENTION, MessageEntity.BOT_COMMAND]
        entity_texts = list(message.parse_entities(types=entity_types).values())
        entity_texts.extend(message.parse_caption_entities(types=entity_types).values())

        for entity_text in entity_texts:
            entity_text = entity_text.casefold()
            if entity_text == mention or entity_text.endswith(mention):
                return True

        return False

    @staticmethod
    def split_media_groups(medias: list[tuple], max_items: int = MEDIA_GROUP_MAX_ITEMS,
                           max_size: int = MEDIA_GROUP_MAX_SIZE) -> list[list]:
        """
        Split medias into groups that Telegram accepts in one request
        :param medias: [(media, size), ...]
        :param max_items: Telegram allows at most 10 items in a media group
        :param max_size: Telegram bot API upload limit of one request
        :return: [[media, ...], ...]
        """
        groups, group, group_size = [], [], 0
        for media, size in medias:
            if group and (len(group) >= max_items or group_size + size > max_size):
                groups.append(group)
                group, group_size = [], 0
            group.append(media)
            group_size += size
        if group:
            groups.append(group)

        return groups

    async def send_media(self, update: Update, images_path: list[str], videos_path: list[str],
                         text: str | RichText = ''):
        def load(path: str, media_class, **kwargs) -> tuple:
            # the file is read here, so it can be closed right away
            with open(path, 'rb') as f:
                return media_class(media=f, **kwargs), os.path.getsize(path)

        medias = [load(image_path, InputMediaDocument) for image_path in images_path]
        for video_path in videos_path:
            if images_path:
                # documents can't be mixed with other types in a media group
                medias.append(load(video_path, InputMediaDocument))
            else:
                medias.append(load(video_path, InputMediaVideo, supports_streaming=True))

        rich_text = RichText.coerce(text)
        text_as_caption = rich_text.utf16_len() <= 1024
        caption = rich_text.text if text_as_caption else ''
        caption_entities = to_message_entities(rich_text) if text_as_caption else None

        groups = self.split_media_groups(medias)
        if len(groups) > 1:
            self.logger.info('Send %s medias in %s groups.', len(medias), len(groups))
        for i, group in enumerate(groups):
            # only the first group carries the caption and quotes the message
            await update.message.reply_media_group(media=group, caption=caption if i == 0 else '',
                                                   caption_entities=caption_entities if i == 0 else None,
                                                   do_quote=self.quote if i == 0 else False,
                                                   read_timeout=MEDIA_GROUP_TIMEOUT,
                                                   write_timeout=MEDIA_GROUP_TIMEOUT)

        if not text_as_caption:
            await self.reply_text(update, text)

    async def get_urls(self, message: Message) -> list:
        urls = []
        self.logger.debug(message)

        if message.text:
            urls = await self.extract_url(message.text)
        if not urls and message.caption:
            urls = await self.extract_url(message.caption)
        if not urls and message.link_preview_options and message.link_preview_options.url:
            urls = await self.extract_url(message.link_preview_options.url)

        if not urls:
            self.logger.error('URL not found.')
        else:
            self.logger.info('Get URL: %s', urls)

        return urls

    async def extract_url(self, text: str) -> list:
        urls = []
        test_split = text.split()
        for msg in test_split:
            if validators.url(msg):
                msg = await self.session.url_strict(msg)  # follow URL redirect, remove tracking code
                if self.url_pattern.match(msg):
                    urls.append(msg)

        return urls
