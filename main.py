import asyncio
import inspect
import json
import os
import smtplib
from datetime import datetime, timedelta
from email.mime.text import MIMEText
from email.header import Header
from typing import Dict, List, Optional

from astrbot.api.all import *
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context, Star, register
import logging

logger = logging.getLogger("astrbot")

@register("daily_diary", "YourName", "每日日记生成器", "1.0.0")
class DailyDiaryPlugin(Star):
    def __init__(self, context: Context, config: dict):
        super().__init__(context)
        self.context = context
        self.config = config
        
        # 数据存储路径
        self.data_dir = os.path.join(os.path.dirname(__file__), "data")
        os.makedirs(self.data_dir, exist_ok=True)
        self.messages_file = os.path.join(self.data_dir, "messages.json")
        self.lock = asyncio.Lock()
        
        # 今日消息缓存 {user_id: [{"time": str, "content": str, "sender_name": str}]}
        self.today_messages: Dict[str, List[dict]] = {}
        self.user_unified_msg_origin: Dict[str, str] = {}
        
        # 加载历史消息
        self._load_messages()
        
        # 启动定时任务
        self.scheduler_task = None
        if self._check_email_config():
            self.scheduler_task = asyncio.create_task(self._scheduler_loop())
            logger.info(f"[DailyDiary] 日记生成器已启动，将在每天 {self.config.get('send_time', '22:00')} 发送日记")
        else:
            logger.warning("[DailyDiary] 邮箱配置不完整，请在管理面板中配置后重启插件")

    def _check_email_config(self) -> bool:
        """检查邮箱配置是否完整"""
        required = ['target_email', 'qq_email', 'qq_email_auth_code']
        return all(self.config.get(key) for key in required)

    def _load_messages(self):
        """加载今日消息"""
        today = datetime.now().strftime("%Y-%m-%d")
        try:
            if os.path.exists(self.messages_file):
                with open(self.messages_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    # 只保留今天的消息
                    if data.get("date") == today:
                        self.today_messages = data.get("messages", {})
                    else:
                        self.today_messages = {}
            else:
                self.today_messages = {}
        except Exception as e:
            logger.error(f"[DailyDiary] 加载消息失败: {e}")
            self.today_messages = {}

    async def _save_messages(self):
        """保存消息到文件"""
        async with self.lock:
            try:
                today = datetime.now().strftime("%Y-%m-%d")
                data = {
                    "date": today,
                    "messages": self.today_messages
                }
                with open(self.messages_file, 'w', encoding='utf-8') as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
            except Exception as e:
                logger.error(f"[DailyDiary] 保存消息失败: {e}")

    async def _maybe_await(self, value):
        if inspect.isawaitable(value):
            return await value
        return value

    async def _get_astrbot_personality(self, messages: List[dict], user_id: str) -> Optional[str]:
        umo = self.user_unified_msg_origin.get(str(user_id))
        if not umo:
            for msg in messages:
                if isinstance(msg, dict):
                    msg_umo = msg.get("umo")
                    if msg_umo:
                        umo = msg_umo
                        break

        persona_manager = getattr(self.context, "persona_manager", None)
        conversation_manager = getattr(self.context, "conversation_manager", None)
        if persona_manager and conversation_manager and umo:
            curr_cid = await self._maybe_await(conversation_manager.get_curr_conversation_id(umo))
            conversation = None
            if curr_cid:
                conversation = await self._maybe_await(conversation_manager.get_conversation(umo, curr_cid))
            persona_id = getattr(conversation, "persona_id", None) if conversation else None
            if persona_id:
                persona = await self._maybe_await(persona_manager.get_persona(persona_id))
                if persona:
                    system_prompt = getattr(persona, "system_prompt", None)
                    if system_prompt:
                        return system_prompt
            if hasattr(persona_manager, "get_default_persona_v3"):
                default_persona = await self._maybe_await(persona_manager.get_default_persona_v3(umo))
                if default_persona:
                    if isinstance(default_persona, dict):
                        prompt = default_persona.get("prompt")
                    else:
                        prompt = getattr(default_persona, "prompt", None)
                    if prompt:
                        return prompt

        if hasattr(self.context, "get_config"):
            config = self.context.get_config()
            if config and "personality" in config:
                return config["personality"]
            if config and "default_personality" in config:
                return config["default_personality"]

        return None

    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def on_private_message(self, event: AstrMessageEvent):
        """监听私聊消息"""
        try:
            user_id = event.get_sender_id()
            user_name = event.get_sender_name()
            message_str = event.message_str.strip()
            umo = getattr(event, "unified_msg_origin", None)
            if umo:
                self.user_unified_msg_origin[str(user_id)] = umo
            
            # 检查是否在启用列表中（如果配置了的话）
            enabled_users = self.config.get("enabled_users", [])
            if enabled_users and str(user_id) not in enabled_users:
                return
            
            # 忽略所有指令消息（以/开头的都忽略）
            if message_str.startswith("/"):
                return
            
            # 记录消息
            if str(user_id) not in self.today_messages:
                self.today_messages[str(user_id)] = []
            
            self.today_messages[str(user_id)].append({
                "time": datetime.now().strftime("%H:%M"),
                "content": message_str,
                "sender_name": user_name,
                "umo": umo
            })
            
            await self._save_messages()
            logger.debug(f"[DailyDiary] 已记录用户 {user_id} 的消息: {message_str[:20]}...")
            
        except Exception as e:
            logger.error(f"[DailyDiary] 处理消息失败: {e}")

    async def _scheduler_loop(self):
        """定时任务循环"""
        while True:
            try:
                now = datetime.now()
                send_time_str = self.config.get("send_time", "22:00")
                
                # 解析发送时间
                try:
                    hour, minute = map(int, send_time_str.split(":"))
                except:
                    hour, minute = 22, 0
                
                # 计算下次发送时间
                next_send = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                if next_send <= now:
                    next_send += timedelta(days=1)
                
                wait_seconds = (next_send - now).total_seconds()
                logger.info(f"[DailyDiary] 下次发送日记时间: {next_send}, 等待 {wait_seconds/3600:.1f} 小时")
                
                await asyncio.sleep(wait_seconds)
                
                # 执行发送
                await self._generate_and_send_diary()
                
                # 清空今日消息
                async with self.lock:
                    self.today_messages = {}
                    await self._save_messages()
                
                # 等待一分钟避免重复触发
                await asyncio.sleep(60)
                
            except Exception as e:
                logger.error(f"[DailyDiary] 定时任务错误: {e}")
                await asyncio.sleep(60)

    async def _generate_and_send_diary(self, target_user: str = None):
        """生成并发送日记"""
        try:
            messages_to_process = {}
            
            if target_user:
                # 指定用户
                if target_user in self.today_messages:
                    messages_to_process[target_user] = self.today_messages[target_user]
            else:
                # 所有用户
                messages_to_process = self.today_messages
            
            if not messages_to_process:
                logger.info("[DailyDiary] 今日无消息记录，跳过日记生成")
                return
            
            for user_id, messages in messages_to_process.items():
                if len(messages) < self.config.get("min_messages", 3):
                    logger.info(f"[DailyDiary] 用户 {user_id} 消息数 {len(messages)} 少于最小限制，跳过")
                    continue
                
                # 生成日记内容
                diary_content = await self._generate_diary_content(messages, user_id)
                
                # 发送邮件
                success = await self._send_email(diary_content, user_id)
                
                if success:
                    logger.info(f"[DailyDiary] 已为用户 {user_id} 生成并发送日记")
                else:
                    logger.error(f"[DailyDiary] 为用户 {user_id} 发送日记失败")
                
        except Exception as e:
            logger.error(f"[DailyDiary] 生成或发送日记失败: {e}")

    async def _generate_diary_content(self, messages: List[dict], user_id: str) -> str:
        """使用 LLM 生成日记内容"""
        try:
            # 构建聊天记录文本
            chat_history = "\n".join([
                f"[{msg['time']}] {msg['sender_name']}: {msg['content']}"
                for msg in messages
            ])
            
            # 获取真实日期
            now = datetime.now()
            today = now.strftime("%Y年%m月%d日")
            today_no_pad = f"{now.year}年{now.month}月{now.day}日"
            weekday = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"][now.weekday()]
            
            # 获取 AstrBot 的人格设定
            personality = await self._get_astrbot_personality(messages, user_id)
            if not personality:
                personality = "一个温柔、细腻、善于观察生活的人"
            
            # 获取 prompt 模板并替换变量
            prompt_template = self.config.get("llm_prompt", "")
            prompt = (prompt_template
                .replace("{{date}}", today)
                .replace("{{weekday}}", weekday)
                .replace("{{personality}}", personality)
                .replace("{{chat_history}}", chat_history))
            
            # 调用 AstrBot 的 LLM 接口
            providers = self.context.get_all_providers()
            if not providers:
                return self._generate_simple_diary(messages, user_id)
            
            provider = providers[0]
            
            response = await provider.text_chat(
                prompt=prompt,
                session_id=f"daily_diary_{user_id}"
            )
            
            diary_text = response.completion_text.strip()
            
            # 清理可能的标题重复
            cleaned_lines = [line.strip() for line in diary_text.splitlines() if line.strip()]
            if cleaned_lines:
                first_line = cleaned_lines[0]
                date_patterns = {
                    today,
                    today_no_pad,
                    f"{today} {weekday}",
                    f"{today}{weekday}",
                    f"{today_no_pad} {weekday}",
                    f"{today_no_pad}{weekday}",
                }
                if first_line.startswith("📖") or first_line.startswith("#") or first_line in date_patterns:
                    cleaned_lines = cleaned_lines[1:]
                diary_text = "\n".join(cleaned_lines).strip()
            
            # 添加统一的标题和页脚
            full_diary = f"""📖 {today} {weekday}

{diary_text}

---
本日记由 AstrBot 日记生成器自动整理生成
记录时间：{datetime.now().strftime("%Y-%m-%d %H:%M")}
消息数量：{len(messages)} 条
"""
            return full_diary
            
        except Exception as e:
            logger.error(f"[DailyDiary] LLM 生成失败，使用简单模式: {e}")
            return self._generate_simple_diary(messages, user_id)

    def _generate_simple_diary(self, messages: List[dict], user_id: str) -> str:
        """简单日记生成（无 LLM 时备用）"""
        today = datetime.now().strftime("%Y年%m月%d日")
        weekday = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"][datetime.now().weekday()]
        
        lines = [f"📖 {today} {weekday}", "", "今天和朋友聊了几句：", ""]
        
        for msg in messages:
            # 简单描述，不直接引用
            content = msg['content']
            if len(content) > 10:
                content = content[:10] + "..."
            lines.append(f"{msg['time']} 左右，聊到了{content}之类的话题")
        
        lines.extend([
            "",
            "---",
            f"记录时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}",
            f"消息数量：{len(messages)} 条"
        ])
        
        return "\n".join(lines)

    async def _send_email(self, content: str, user_id: str) -> bool:
        """发送日记到邮箱"""
        try:
            target_email = self.config.get("target_email")
            qq_email = self.config.get("qq_email")
            auth_code = self.config.get("qq_email_auth_code")
            
            if not all([target_email, qq_email, auth_code]):
                logger.error("[DailyDiary] 邮箱配置不完整，无法发送")
                return False
            
            # 构建邮件
            today = datetime.now().strftime("%Y年%m月%d日")
            msg = MIMEText(content, 'plain', 'utf-8')
            msg['From'] = qq_email
            msg['To'] = target_email
            msg['Subject'] = f"{today} 日记"
            
            # 发送邮件
            smtp_server = "smtp.qq.com"
            smtp_port = 465
            
            server = smtplib.SMTP_SSL(smtp_server, smtp_port)
            server.login(qq_email, auth_code)
            server.sendmail(qq_email, [target_email], msg.as_string())
            server.quit()
            
            logger.info(f"[DailyDiary] 日记已成功发送到 {target_email}")
            return True
            
        except Exception as e:
            logger.error(f"[DailyDiary] 发送邮件失败: {e}")
            return False

    @filter.command("diary")
    async def cmd_diary(self, event: AstrMessageEvent):
        """查看今日日记状态"""
        user_id = str(event.get_sender_id())
        messages = self.today_messages.get(user_id, [])
        
        if not messages:
            yield event.plain_result("📭 今天还没有记录任何消息呢，和我聊聊天吧~")
            return
        
        msg_count = len(messages)
        yield event.plain_result(f"📊 今日已记录 {msg_count} 条消息\n⏰ 日记将在 {self.config.get('send_time', '22:00')} 自动生成并发送到邮箱\n💡 使用 /diary_send 可立即生成发送")

    @filter.command("diary_send")
    async def cmd_diary_send(self, event: AstrMessageEvent):
        """立即生成并发送日记"""
        user_id = str(event.get_sender_id())
        messages = self.today_messages.get(user_id, [])
        
        if not messages:
            yield event.plain_result("📭 今天还没有记录任何消息，无法生成日记")
            return
        
        if len(messages) < self.config.get("min_messages", 3):
            yield event.plain_result(f"⚠️ 消息数量不足（当前 {len(messages)} 条，最少需要 {self.config.get('min_messages', 3)} 条）")
            return
        
        yield event.plain_result("📝 正在生成日记，请稍候...")
        
        try:
            await self._generate_and_send_diary(target_user=user_id)
            yield event.plain_result(f"✅ 日记已生成并发送到 {self.config.get('target_email', '未配置邮箱')}")
        except Exception as e:
            yield event.plain_result(f"❌ 发送失败: {str(e)}")

    @filter.command("diary_config")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_diary_config(self, event: AstrMessageEvent):
        """查看当前配置（仅管理员）"""
        config_info = f"""📋 日记生成器配置：
        
📧 接收邮箱：{self.config.get('target_email') or '未配置'}
📤 发送邮箱：{self.config.get('qq_email') or '未配置'}
⏰ 发送时间：{self.config.get('send_time', '22:00')}
📝 最小消息数：{self.config.get('min_messages', 3)}
👥 启用用户：{self.config.get('enabled_users') or '所有用户'}

💡 请在 AstrBot 管理面板 -> 插件配置中修改设置
"""
        yield event.plain_result(config_info)

    async def terminate(self):
        """插件卸载时清理"""
        if self.scheduler_task:
            self.scheduler_task.cancel()
            try:
                await self.scheduler_task
            except asyncio.CancelledError:
                pass
        logger.info("[DailyDiary] 日记生成器已停止")
