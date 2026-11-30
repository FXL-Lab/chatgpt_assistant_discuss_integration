# -*- coding: utf-8 -*-

import base64
import hashlib
import json
import logging
import re
import time
import markdown
from datetime import timedelta
import phonenumbers

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools import email_normalize, html2plaintext
from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAI, RateLimitError
from markupsafe import Markup, escape
from ..file_support import CHAT_ATTACHMENT_MIME_TYPES, MAX_CHAT_ATTACHMENT_BYTES, MAX_CHAT_ATTACHMENTS_TOTAL_BYTES

_logger = logging.getLogger(__name__)
_EMAIL_PATTERN = re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.IGNORECASE)

DEFAULT_CHATGPT_INACTIVITY_SYSTEM_PROMPT = (
    "Write one brief, friendly check-in message for the visitor who has not replied. "
    "Do not mention inactivity timers or invent details. Return only the message."
)


def _get_openai_model_options(env, current_values=()):
    config_parameter = env['ir.config_parameter'].sudo()
    try:
        model_ids = json.loads(config_parameter.get_param(
            'chatgpt_assistant_discuss_integration.available_models', '[]'
        ))
    except (json.JSONDecodeError, TypeError):
        model_ids = []

    values = {model_id for model_id in model_ids if isinstance(model_id, str) and model_id}
    values.update(model_id for model_id in current_values if isinstance(model_id, str) and model_id)
    default_model = config_parameter.get_param('chatgpt_assistant_discuss_integration.default_model')
    if default_model:
        values.add(default_model)
    return [(model_id, model_id) for model_id in sorted(values)]


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    enable_chatgpt_assistant_response = fields.Boolean(
        string="Enable ChatGPT Assistant Response",
        help="Check this box to enable ChatGPT Assistant to respond to messages on Discuss app and website livechat",
        config_parameter="chatgpt_assistant_discuss_integration.enable_chatgpt_assistant_response",
        default=False
    )
    chatgpt_api_key = fields.Char(
        string="API Key",
        help="Provide ChatGPT API key here",
        config_parameter="chatgpt_assistant_discuss_integration.chatgpt_api_key"
    )
    chatgpt_default_model = fields.Selection(
        selection=lambda self: _get_openai_model_options(
            self.env, self.mapped('chatgpt_default_model')
        ),
        string="Default OpenAI Model",
        help="Model used for ChatGPT responses unless a livechat channel overrides it",
        config_parameter="chatgpt_assistant_discuss_integration.default_model"
    )
    chatgpt_default_instructions = fields.Text(
        string="Default Assistant Instructions",
        help="Instructions used unless a livechat channel provides its own",
    )
    chatgpt_models_last_updated = fields.Char(
        string="Models Last Refreshed",
        config_parameter="chatgpt_assistant_discuss_integration.models_last_updated",
        readonly=True,
    )
    prompt_id = fields.Char(
        string="Prompt ID",
        help="Provide the OpenAI dashboard prompt ID used for responses",
        config_parameter="chatgpt_assistant_discuss_integration.prompt_id"
    )

    @api.model
    def get_values(self):
        values = super().get_values()
        values.update(
            chatgpt_default_instructions=self.env['ir.config_parameter'].sudo().get_param(
                'chatgpt_assistant_discuss_integration.default_instructions', ''
            )
        )
        return values

    def set_values(self):
        super().set_values()
        self.env['ir.config_parameter'].sudo().set_param(
            'chatgpt_assistant_discuss_integration.default_instructions',
            self.chatgpt_default_instructions or '',
        )

    def action_refresh_openai_models(self):
        self.ensure_one()
        if not self.env.is_admin():
            raise UserError(_("Only administrators can refresh OpenAI models."))

        self.set_values()
        config_parameter = self.env['ir.config_parameter'].sudo()
        api_key = config_parameter.get_param('chatgpt_assistant_discuss_integration.chatgpt_api_key')
        if not api_key:
            raise UserError(_("Configure the OpenAI API key before refreshing models."))

        try:
            response_models = OpenAI(api_key=api_key, timeout=20.0).models.list()
        except Exception as error:
            _logger.exception("Could not retrieve OpenAI models")
            raise UserError(_("Could not retrieve models from OpenAI. Check the API key and connection.")) from error

        excluded_terms = ('realtime', 'audio', 'transcribe', 'tts', 'embedding', 'moderation', 'dall-e', 'image', 'sora')
        supported_prefixes = ('gpt-', 'o1', 'o3', 'o4', 'chatgpt-', 'ft:gpt-', 'ft:o1', 'ft:o3', 'ft:o4')
        model_ids = sorted({
            model.id for model in response_models
            if model.id.startswith(supported_prefixes)
            and not any(term in model.id.lower() for term in excluded_terms)
        })
        if not model_ids:
            raise UserError(_("No supported text-generation models were returned by OpenAI."))

        config_parameter.set_param(
            'chatgpt_assistant_discuss_integration.available_models', json.dumps(model_ids)
        )
        config_parameter.set_param(
            'chatgpt_assistant_discuss_integration.models_last_updated',
            fields.Datetime.to_string(fields.Datetime.now()),
        )
        return {'type': 'ir.actions.client', 'tag': 'reload'}


class Channel(models.Model):
    _inherit = 'discuss.channel'

    # These field will not store in the database, it is only used to store some temporary value
    # to send notification correctly to the livechat and admin panel
    chatgpt_message_text = fields.Char(default=None, store=False)
    should_generate_chatgpt_response = fields.Boolean(default=False, store=False)

    # enable/disable ChatGPT assistant response in specific channel
    enable_chatgpt_assistant_response = fields.Boolean(
        string="Enable ChatGPT assistant response in this channel",
        help="Check this box to enable ChatGPT assistant to respond to messages this channel",
        default=True,
    )
    
    # Store conversation IDs per session/user for OpenAI Responses API context.
    chatgpt_conversation_sessions = fields.Text(
        string="ChatGPT Conversation Sessions",
        help="JSON mapping of session/user IDs to OpenAI conversation IDs",
        default='{}',
    )
    chatgpt_conversation_prompt_hashes = fields.Text(
        string="ChatGPT Conversation Prompt Hashes",
        help="JSON mapping of session/user IDs to their conversation's developer prompt hash",
        default='{}',
        copy=False,
    )
    
    # Track which conversations were started by ChatGPT to maintain continuity
    chatgpt_active_conversations = fields.Text(
        string="ChatGPT Active Conversations",
        help="JSON mapping of session/user IDs to track if ChatGPT started the conversation",
        default='{}',
    )
    chatgpt_last_message_at = fields.Datetime(
        string="Last Chat Message",
        copy=False,
        index=True,
    )
    chatgpt_inactivity_followup_sent = fields.Boolean(
        string="Inactivity Follow-up Sent",
        default=False,
        copy=False,
    )
    chatgpt_crm_lead_id = fields.Many2one(
        'crm.lead',
        string="CRM Lead",
        copy=False,
        index=True,
        readonly=True,
        ondelete='set null',
    )
    chatgpt_crm_internal_note_id = fields.Many2one(
        'mail.message',
        string="CRM Chat Transcript Note",
        copy=False,
        index=True,
        readonly=True,
        ondelete='set null',
    )

    def _message_post_after_hook(self, message, msg_vals):
        result = super(Channel, self)._message_post_after_hook(message, msg_vals=msg_vals)

        self.chatgpt_message_text = None
        self.should_generate_chatgpt_response = False
        if self.env.context.get('chatgpt_inactivity_followup'):
            if self.channel_type == 'livechat':
                self._sync_chatgpt_crm_internal_note()
            return result

        if msg_vals.get('message_type') == 'comment':
            self.sudo().write({
                'chatgpt_last_message_at': fields.Datetime.now(),
                'chatgpt_inactivity_followup_sent': False,
            })
            if self.channel_type == 'livechat':
                _logger.info(
                    "CRM contact capture hook reached: channel_id=%s message_id=%s "
                    "message_type=%s visitor_id=%s author_guest_id=%s author_partner_id=%s",
                    self.id,
                    message.id,
                    message.message_type,
                    self.livechat_visitor_id.id,
                    message.author_guest_id.id,
                    message.author_id.id,
                )
                try:
                    with self.env.cr.savepoint():
                        self._capture_visitor_contact_details(message)
                except Exception:
                    _logger.exception(
                        "CRM contact capture failed: channel_id=%s message_id=%s livechat_channel_id=%s",
                        self.id,
                        message.id,
                        self.livechat_channel_id.id,
                    )
                self._sync_chatgpt_crm_internal_note()

        config_parameter = self.env['ir.config_parameter'].sudo()
        enable_chatgpt_assistant_response = config_parameter.get_param(
            'chatgpt_assistant_discuss_integration.enable_chatgpt_assistant_response'
        )
        if not enable_chatgpt_assistant_response or not self.enable_chatgpt_assistant_response:
            self.should_generate_chatgpt_response = False
            return result
        prompt = msg_vals.get('body') or ''
        attachments = message.sudo().attachment_ids
        if not prompt and not attachments:
            self.should_generate_chatgpt_response = False
            return result

        # Odoo 18 deactivates the session before posting the localized leave notification.
        _logger.info("livechat_active: %s", self.livechat_active)
        if self.channel_type == 'livechat' and not self.livechat_active:
            self.should_generate_chatgpt_response = False
            _logger.info("Closed livechat session detected for channel %s", self.id)
            session_key = self._get_session_key(msg_vals)
            self.reset_chatgpt_conversation(session_key=session_key)
            return result
        if isinstance(msg_vals.get('body'), Markup) and str(msg_vals.get('body')).startswith('<p>Rating:'):
            self.should_generate_chatgpt_response = False
            _logger.info("Message is a rating")
            # Reset the conversation after rating (conversation typically ends after rating)
            session_key = self._get_session_key(msg_vals)
            self.reset_chatgpt_conversation(session_key=session_key)
            return result

        if self.channel_type == 'livechat':
            if self.env['im_livechat.channel'].browse(self.livechat_channel_id.id).enable_chatgpt_assistant_response_channel == False:
                self.should_generate_chatgpt_response = False
                _logger.info("Livechat channel is disabled for ChatGPT assistant response")
                return result
            else:
                livechat_channel = self.env['im_livechat.channel'].browse(self.livechat_channel_id.id)
                model = livechat_channel.chatgpt_model
                instructions = livechat_channel.chatgpt_instructions
                _logger.info("Livechat channel is enabled for ChatGPT assistant response")
        else:
            _logger.info("Channel is not livechat")
            self.should_generate_chatgpt_response = False
            return result

        chatgpt_channel_id = self.env.ref('chatgpt_assistant_discuss_integration.channel_chatgpt')
        partner_chatgpt = self.env.ref("chatgpt_assistant_discuss_integration.partner_chatgpt")
        author_id = msg_vals.get('author_id')
        chatgpt_name = str(partner_chatgpt.name or '') + ', '

        is_chatgpt_private_channel = (
                author_id != partner_chatgpt.id
                and (chatgpt_name in msg_vals.get('record_name', '') or 'ChatGPT,' in msg_vals.get('record_name', ''))
                and self.channel_type == 'chat'
        )

        is_chatgpt_public_channel = (
                author_id != partner_chatgpt.id
                and msg_vals.get('model', '') == 'discuss.channel'
                and msg_vals.get('res_id', 0) == chatgpt_channel_id.id
        )

        # All operator availability and handoff logic is now handled in _should_chatgpt_respond()
        session_key = self._get_session_key(msg_vals) if self.channel_type == 'livechat' else None

        should_chatgpt_respond_livechat = (
                author_id != partner_chatgpt.id
                and (not self.env.user
                     or (
                             not self.env.user.has_group('im_livechat.im_livechat_group_user')
                             and not self.env.user.has_group('im_livechat.im_livechat_group_manager')
                     )
                     )
                and self.channel_type == 'livechat'
                and self._should_chatgpt_respond(msg_vals)  # Use unified handoff logic
        )

        self.should_generate_chatgpt_response = (
                is_chatgpt_private_channel
                or is_chatgpt_public_channel
                or should_chatgpt_respond_livechat
        )

        if self.should_generate_chatgpt_response:
            try:
                self.chatgpt_message_text = self._get_chatgpt_response(
                    prompt=prompt,
                    model=model,
                    instructions=instructions,
                    msg_vals=msg_vals,
                    attachments=attachments,
                )
            except Exception as e:
                _logger.error(f"message_post_after_hook error: {e}")
                # Set friendly error message instead of raising
                self.chatgpt_message_text = "Sorry, I'm experiencing technical difficulties. Please try again later."

        return result

    def _find_compatible_chatgpt_partner(self, lead, partner, email, phone):
        Partner = self.env['res.partner'].sudo()
        compatible_company_ids = lead.company_id.ids + [False]

        if partner and partner.company_id and partner.company_id != lead.company_id:
            _logger.info(
                "Skipping CRM partner link due to company mismatch: channel_id=%s "
                "lead_id=%s lead_company_id=%s partner_company_id=%s",
                self.id,
                lead.id,
                lead.company_id.id or False,
                partner.company_id.id,
            )
            partner = Partner

        if not partner and email:
            partner = Partner.search([
                ('email_normalized', '=', email),
                ('company_id', 'in', compatible_company_ids),
            ], limit=1)
        if not partner and phone:
            partner = Partner.search([
                ('company_id', 'in', compatible_company_ids),
                '|',
                ('phone', '=', phone),
                ('mobile', '=', phone),
            ], limit=1)
        return partner

    def _capture_visitor_contact_details(self, message):
        self.ensure_one()
        visitor = self.livechat_visitor_id.sudo()
        if message.message_type != 'comment':
            _logger.info(
                "CRM contact capture skipped: channel_id=%s message_id=%s reason=not_comment message_type=%s",
                self.id,
                message.id,
                message.message_type,
            )
            return

        guest = message.author_guest_id.sudo()
        if not visitor and not guest:
            _logger.info(
                "CRM contact capture skipped: channel_id=%s message_id=%s reason=no_visitor_or_guest",
                self.id,
                message.id,
            )
            return

        visitor_partner = visitor.partner_id.sudo() if visitor else self.env['res.partner']
        is_visitor_message = bool(guest) or bool(
            visitor_partner and message.author_id == visitor_partner
        )
        _logger.info(
            "CRM contact capture author check: channel_id=%s message_id=%s visitor_id=%s "
            "visitor_partner_id=%s author_guest_id=%s author_partner_id=%s is_visitor_message=%s",
            self.id,
            message.id,
            visitor.id or False,
            visitor_partner.id,
            guest.id,
            message.author_id.id,
            is_visitor_message,
        )
        if not is_visitor_message:
            _logger.info(
                "CRM contact capture skipped: channel_id=%s message_id=%s reason=author_is_not_visitor",
                self.id,
                message.id,
            )
            return

        message_text = html2plaintext(message.body or '')
        email_match = _EMAIL_PATTERN.search(message_text)
        email = email_normalize(email_match.group(0)) if email_match else False

        country_code = (visitor.country_id.code if visitor else False) or (
            guest.country_id.code if guest else False
        ) or (
            visitor_partner.country_id.code if visitor_partner else None
        ) or self.env.company.country_id.code or 'HU'
        phone = False
        try:
            for match in phonenumbers.PhoneNumberMatcher(message_text, country_code):
                if phonenumbers.is_valid_number(match.number):
                    phone = phonenumbers.format_number(match.number, phonenumbers.PhoneNumberFormat.E164)
                    break
        except (phonenumbers.NumberParseException, ValueError):
            _logger.debug("Could not parse a phone number in livechat channel %s", self.id)

        _logger.info(
            "CRM contact extraction result: channel_id=%s message_id=%s email_found=%s "
            "phone_found=%s phone_country=%s",
            self.id,
            message.id,
            bool(email),
            bool(phone),
            country_code,
        )
        if not email and not phone:
            _logger.info(
                "CRM contact capture skipped: channel_id=%s message_id=%s reason=no_contact_details_detected",
                self.id,
                message.id,
            )
            return

        Partner = self.env['res.partner'].sudo()
        partner = (
            visitor.chatgpt_contact_partner_id.sudo() if visitor else Partner
        ) or visitor_partner

        lead = self.chatgpt_crm_lead_id.sudo()
        new_lead = not lead
        if new_lead:
            livechat_settings = self.livechat_channel_id.sudo()
            lead_name = livechat_settings.chatgpt_crm_lead_name or livechat_settings.name
            lead = self.env['crm.lead'].sudo().create({
                'name': f"{lead_name.strip()} #{self.id}",
                'type': 'opportunity',
                'contact_name': visitor_partner.name if visitor_partner else (
                    visitor.display_name if visitor else guest.name
                ),
                'email_from': email or False,
                'phone': phone or False,
                'mobile': phone or False,
                'user_id': livechat_settings.chatgpt_crm_lead_user_id.id or False,
            })
            self.sudo().write({'chatgpt_crm_lead_id': lead.id})

        if not lead.partner_id:
            partner = self._find_compatible_chatgpt_partner(lead, partner, email, phone)
        else:
            partner = Partner

        values = {}
        if not new_lead and lead.type == 'lead':
            values['type'] = 'opportunity'
        if partner and not lead.partner_id:
            values['partner_id'] = partner.id
        if email and not lead.email_from:
            values['email_from'] = email
        elif new_lead and partner and not lead.email_from and partner.email:
            values['email_from'] = partner.email
        if phone:
            if not lead.mobile:
                values['mobile'] = phone
            if not lead.phone:
                values['phone'] = phone
        elif new_lead and partner:
            if not lead.mobile and (partner.mobile or partner.phone):
                values['mobile'] = partner.mobile or partner.phone
            if not lead.phone and (partner.phone or partner.mobile):
                values['phone'] = partner.phone or partner.mobile

        if values:
            lead.write(values)

        if new_lead:
            _logger.info(
                "CRM opportunity created from livechat: channel_id=%s message_id=%s "
                "livechat_channel_id=%s lead_id=%s partner_id=%s email_found=%s phone_found=%s",
                self.id,
                message.id,
                livechat_settings.id,
                lead.id,
                partner.id or False,
                bool(email),
                bool(phone),
            )
        elif values:
            _logger.info(
                "CRM opportunity updated from livechat: channel_id=%s message_id=%s "
                "lead_id=%s updated_fields=%s",
                self.id,
                message.id,
                lead.id,
                ','.join(sorted(values)),
            )
        else:
            _logger.info(
                "CRM opportunity already linked with no missing fields: channel_id=%s "
                "message_id=%s lead_id=%s",
                self.id,
                message.id,
                lead.id,
            )

    def _sync_chatgpt_crm_internal_note(self):
        self.ensure_one()
        lead = self.chatgpt_crm_lead_id.sudo()
        if not lead:
            return

        try:
            messages = self.env['mail.message'].sudo().search([
                ('model', '=', 'discuss.channel'),
                ('res_id', '=', self.id),
                ('message_type', '=', 'comment'),
            ], order='date asc, id asc')
            transcript = []
            for chat_message in messages:
                content = html2plaintext(chat_message.body or '').strip()
                if not content:
                    continue
                author = chat_message.author_id.name if chat_message.author_id else _('Visitor')
                safe_content = escape(content).replace('\n', Markup('<br/>'))
                transcript.append(
                    Markup('<p><strong>{}</strong>: {}</p>').format(escape(author), safe_content)
                )
            if not transcript:
                return

            note_body = Markup('<p><strong>{}</strong></p>{}').format(
                escape(_('Livechat transcript')),
                Markup('').join(transcript),
            )
            note = self.chatgpt_crm_internal_note_id.sudo()
            if note and note.model == 'crm.lead' and note.res_id == lead.id:
                note.write({'body': note_body})
                return

            note = lead.message_post(
                body=note_body,
                message_type='comment',
                subtype_xmlid='mail.mt_note',
            )
            self.sudo().write({'chatgpt_crm_internal_note_id': note.id})
        except Exception:
            _logger.exception("Could not sync livechat transcript to CRM for channel %s", self.id)

    def _get_session_key(self, msg_vals):
        """Generate a unique session key for thread management"""
        if self.channel_type == 'livechat':
            # For livechat, use the channel UUID or anonymous user session
            # This ensures each livechat session gets its own thread
            session_key = f"livechat_{self.uuid or self.id}"
            # If there's a specific visitor/customer, include that info
            if hasattr(self, 'livechat_visitor_id') and self.livechat_visitor_id:
                session_key = f"livechat_{self.livechat_visitor_id.id}_{self.id}"
        else:
            # For regular channels, use author_id to separate conversations per user
            author_id = msg_vals.get('author_id')
            session_key = f"channel_{self.id}_user_{author_id}"
        return session_key

    def _get_chatgpt_vector_store_id(self):
        self.ensure_one()
        if self.channel_type != 'livechat' or not self.livechat_channel_id:
            return ''
        return (self.livechat_channel_id.chatgpt_vector_store_id or '').strip()

    def _get_conversation_for_session(self, session_key, client, instructions):
        """Get or create an OpenAI conversation for a specific session."""
        try:
            conversation_sessions = json.loads(self.chatgpt_conversation_sessions or '{}')
        except (json.JSONDecodeError, TypeError):
            conversation_sessions = {}
        try:
            prompt_hashes = json.loads(self.chatgpt_conversation_prompt_hashes or '{}')
        except (json.JSONDecodeError, TypeError):
            prompt_hashes = {}

        prompt_hash = hashlib.sha256(instructions.encode('utf-8')).hexdigest()
        conversation_id = conversation_sessions.get(session_key)
        prompt_changed = conversation_id and prompt_hashes.get(session_key) != prompt_hash
        is_new_conversation = not conversation_id or bool(prompt_changed)

        if is_new_conversation:
            conversation = client.conversations.create()
            conversation_id = conversation.id
            conversation_sessions[session_key] = conversation_id
            prompt_hashes[session_key] = prompt_hash
            self.sudo().write({
                'chatgpt_conversation_sessions': json.dumps(conversation_sessions),
                'chatgpt_conversation_prompt_hashes': json.dumps(prompt_hashes),
            })
            reason = 'instructions_changed' if prompt_changed else 'new_session'
            _logger.info(
                "Created OpenAI conversation for session %s in channel %s: reason=%s",
                session_key, self.id, reason,
            )
        else:
            _logger.info(
                "Using existing OpenAI conversation for session %s in channel %s",
                session_key, self.id,
            )

        return conversation_id, conversation_sessions, prompt_hashes, prompt_hash, is_new_conversation

    def _replace_invalid_conversation(
        self, session_key, conversation_sessions, prompt_hashes, prompt_hash, client
    ):
        """Replace a deleted or invalid OpenAI conversation for a session."""
        conversation = client.conversations.create()
        conversation_id = conversation.id
        conversation_sessions[session_key] = conversation_id
        prompt_hashes[session_key] = prompt_hash
        self.sudo().write({
            'chatgpt_conversation_sessions': json.dumps(conversation_sessions),
            'chatgpt_conversation_prompt_hashes': json.dumps(prompt_hashes),
        })
        _logger.warning(
            "Created replacement OpenAI conversation for session %s in channel %s",
            session_key, self.id,
        )
        return conversation_id

    def _log_openai_response_usage(self, response, request_type, model, attachment_count=0):
        usage = getattr(response, 'usage', None)
        if not usage:
            _logger.warning(
                "OpenAI response has no usage data: request_type=%s channel_id=%s model=%s",
                request_type, self.id, model,
            )
            return

        input_details = getattr(usage, 'input_tokens_details', None)
        _logger.info(
            "OpenAI response usage: request_type=%s channel_id=%s response_id=%s model=%s "
            "input_tokens=%s cached_tokens=%s cache_write_tokens=%s output_tokens=%s "
            "total_tokens=%s attachment_count=%s",
            request_type,
            self.id,
            getattr(response, 'id', None),
            model,
            usage.input_tokens,
            getattr(input_details, 'cached_tokens', None),
            getattr(input_details, 'cache_write_tokens', None),
            usage.output_tokens,
            usage.total_tokens,
            attachment_count,
        )

    def _notify_thread(self, message, msg_vals, **kwargs):
        try:
            rdata = super(Channel, self)._notify_thread(message, msg_vals=msg_vals, **kwargs)
        except Exception as e:
            _logger.error(e)
            return {}

        author_id = msg_vals.get('author_id')
        partner_chatgpt = self.env.ref("chatgpt_assistant_discuss_integration.partner_chatgpt")
        
        # Check if a human operator is sending a message in a livechat channel
        if (self.channel_type == 'livechat' and 
            author_id != partner_chatgpt.id and 
            self.env.user and 
            (self.env.user.has_group('im_livechat.im_livechat_group_user') or 
             self.env.user.has_group('im_livechat.im_livechat_group_manager'))):
            # A human operator is responding, hand off the conversation
            session_key = self._get_session_key(msg_vals)
            self._handoff_conversation_to_human(session_key)

        # If we have a ChatGPT response ready, post it
        if not self.should_generate_chatgpt_response or not self.chatgpt_message_text:
            return rdata
        
        user_chatgpt = self.env.ref("chatgpt_assistant_discuss_integration.user_chatgpt")
        chatgpt_name = str(partner_chatgpt.name or '') + ', '
        chatgpt_channel_id = self.env.ref('chatgpt_assistant_discuss_integration.channel_chatgpt')

        is_chatgpt_private_channel = (
                author_id != partner_chatgpt.id
                and (chatgpt_name in msg_vals.get('record_name', '') or 'ChatGPT,' in msg_vals.get('record_name', ''))
                and self.channel_type == 'chat'
        )

        is_chatgpt_public_channel = (
                author_id != partner_chatgpt.id
                and msg_vals.get('model', '') == 'discuss.channel'
                and msg_vals.get('res_id', 0) == chatgpt_channel_id.id
        )

        # Post the response based on channel type
        if is_chatgpt_private_channel:
            self.with_user(user_chatgpt).message_post(
                body=Markup(self._linkify_text(self.chatgpt_message_text)),
                message_type='comment',
                subtype_xmlid='mail.mt_comment'
            )
        elif is_chatgpt_public_channel:
            chatgpt_channel_id.with_user(user_chatgpt).message_post(
                body=Markup(self._linkify_text(self.chatgpt_message_text)),
                message_type='comment',
                subtype_xmlid='mail.mt_comment'
            )
        elif self.channel_type == 'livechat':
            # For livechat, always post if we generated a response (including error messages)
            self.with_user(user_chatgpt).sudo().message_post(
                body=Markup(self._linkify_text(self.chatgpt_message_text)),
                message_type='comment',
                subtype_xmlid='mail.mt_comment'
            )

        return rdata

    def _linkify_text(self, text):
        """Convert URLs and markdown syntax to HTML using the markdown library."""
        if not text:
            return text
        
        # Configure markdown with minimal extensions for livechat
        md = markdown.Markdown(extensions=[
            'nl2br',        # Convert newlines to <br>
        ])
        
        # Convert markdown to HTML
        html_text = md.convert(text)
        
        # Ensure all <a> tags have target="_blank" and security attributes
        def add_target_blank_to_links(text):
            # Pattern to find <a> tags
            link_pattern = r'<a\s+([^>]*?)href\s*=\s*["\']([^"\']*)["\']([^>]*?)>'
            
            def replace_link(match):
                before_href = match.group(1)
                url = match.group(2)
                after_href = match.group(3)
                
                # Check if target="_blank" is already present
                if 'target=' not in before_href + after_href:
                    # Add target="_blank" and security attributes
                    return f'<a {before_href}href="{url}"{after_href} target="_blank" rel="noreferrer noopener">'
                else:
                    # Link already has target attribute, just ensure it's _blank
                    full_tag = f'<a {before_href}href="{url}"{after_href}>'
                    # Replace any existing target with _blank
                    full_tag = re.sub(r'target\s*=\s*["\'][^"\']*["\']', 'target="_blank"', full_tag)
                    # Add security attributes if not present
                    if 'rel=' not in full_tag:
                        full_tag = full_tag[:-1] + ' rel="noreferrer noopener">'
                    return full_tag
            
            return re.sub(link_pattern, replace_link, text)
        
        # Apply target="_blank" to markdown-generated links
        html_text = add_target_blank_to_links(html_text)
        
        # Phone number linkification
        def replace_phone_numbers(text):
            # Split by HTML tags to avoid processing content inside tags
            parts = re.split(r'(<[^>]*>)', text)
            result_parts = []
            
            # Pattern for international phone numbers with + prefix
            # Matches: +421 907 187 800, +1 (555) 123-4567, +44-20-1234-5678, etc.
            # Requires at least 7 digits total (minimum phone number length)
            phone_pattern = r'\+\d{1,4}[\s\-\.\(\)]*(?:\d[\s\-\.\(\)]*){6,14}\d'
            
            for i, part in enumerate(parts):
                # Only process text parts (odd indices), not HTML tags
                if i % 2 == 0:
                    def replace_phone(match):
                        phone_display = match.group(0)
                        # Strip all formatting for the tel: URI (keep only + and digits)
                        phone_uri = re.sub(r'[^\d+]', '', phone_display)
                        return f'<a href="tel:{phone_uri}">{phone_display}</a>'
                    
                    part = re.sub(phone_pattern, replace_phone, part)
                
                result_parts.append(part)
            
            return ''.join(result_parts)
        
        # Apply phone number linkification
        html_text = replace_phone_numbers(html_text)
        
        # Additional URL linkification for URLs not in markdown links
        # This handles plain URLs that aren't already in [text](url) format
        def replace_urls_not_in_html(text):
            # Split by HTML tags to avoid processing content inside tags
            parts = re.split(r'(<[^>]*>)', text)
            result_parts = []
            
            url_pattern = r'(?<!href=["\'])(?<!href=")(?<!href=\')(?:https?://|www\.)(?:[a-zA-Z0-9]|[$-_@.&+]|[!*\(\),]|(?:%[0-9a-fA-F][0-9a-fA-F]))+'
            
            for i, part in enumerate(parts):
                if i % 2 == 0:  # Not an HTML tag
                    def make_link(match):
                        url = match.group(0)
                        href = url if url.startswith(('http://', 'https://')) else 'http://' + url
                        return f'<a href="{href}" target="_blank" rel="noreferrer noopener">{url}</a>'
                    
                    part = re.sub(url_pattern, make_link, part)
                result_parts.append(part)
            
            return ''.join(result_parts)
        
        # Apply additional URL processing
        processed_text = replace_urls_not_in_html(html_text)
        
        return processed_text

    def _get_chatgpt_response(self, prompt, model=None, instructions=None, msg_vals=None, attachments=None):
        config_parameter = self.env['ir.config_parameter'].sudo()
        chatgpt_api_key = config_parameter.get_param('chatgpt_assistant_discuss_integration.chatgpt_api_key')
        model = model or config_parameter.get_param('chatgpt_assistant_discuss_integration.default_model')
        instructions = instructions or config_parameter.get_param(
            'chatgpt_assistant_discuss_integration.default_instructions'
        )

        if not chatgpt_api_key or not chatgpt_api_key.strip():
            _logger.error("OpenAI request skipped: no API key is configured for channel %s", self.id)
            return "The chat assistant is not configured. Please contact an administrator."

        if not model or not instructions:
            _logger.error("OpenAI request skipped: model or instructions are not configured for channel %s", self.id)
            return "The chat assistant is not configured. Please contact an administrator."

        try:
            input_content = self._prepare_chatgpt_input(prompt, attachments)
        except ValueError as error:
            _logger.warning("OpenAI attachment input rejected for channel %s: %s", self.id, error)
            return str(error)

        session_key = self._get_session_key(msg_vals or {})

        include_developer_prompt = False
        try:
            client = OpenAI(api_key=chatgpt_api_key)
            (
                conversation_id,
                conversation_sessions,
                prompt_hashes,
                prompt_hash,
                include_developer_prompt,
            ) = self._get_conversation_for_session(session_key, client, instructions)

            max_retries = 2
            
            for retry in range(max_retries):
                try:
                    input_items = []
                    if include_developer_prompt:
                        input_items.append({'role': 'developer', 'content': instructions})
                    input_items.append({'role': 'user', 'content': input_content})
                    response_params = {
                        'model': model,
                        'input': input_items,
                        'conversation': conversation_id,
                    }
                    vector_store_id = self._get_chatgpt_vector_store_id()
                    if vector_store_id:
                        response_params['tools'] = [{
                            'type': 'file_search',
                            'vector_store_ids': [vector_store_id],
                        }]
                    _logger.info(
                        "Sending OpenAI request: request_type=chat channel_id=%s model=%s "
                        "attempt=%s attachment_count=%s",
                        self.id, model, retry + 1, len(attachments or []),
                    )
                    response = client.responses.create(**response_params)
                    self._log_openai_response_usage(
                        response, 'chat', model, attachment_count=len(attachments or [])
                    )
                    if response.status != 'completed' or not response.output_text:
                        _logger.error(f"Response status error for session {session_key}: {response.status}")
                        raise RuntimeError(response.error.message if response.error else f"Unexpected response status: {response.status}")

                    message_text = response.output_text
                    _logger.info("ChatGPT response generated for session %s", session_key)
                    self._mark_chatgpt_conversation_active(session_key)
                    return message_text
                            
                except Exception as error:
                    if "conversation" in str(error).lower() and ("not found" in str(error).lower() or "invalid" in str(error).lower()):
                        _logger.warning(f"Conversation {conversation_id} is invalid for session {session_key}, creating a replacement")
                        conversation_id = self._replace_invalid_conversation(
                            session_key, conversation_sessions, prompt_hashes, prompt_hash, client
                        )
                        include_developer_prompt = True
                        continue
                    if isinstance(error, RateLimitError) and retry < max_retries - 1:
                        wait_time = 10
                        _logger.warning(f"Rate limit error during API call for session {session_key}, waiting {wait_time}s before retry {retry + 1}/{max_retries}")
                        time.sleep(wait_time)
                        continue
                    elif isinstance(error, RateLimitError):
                        # Final retry exhausted for rate limit
                        _logger.error(f"Rate limit exceeded during API call after {max_retries} retries for session {session_key}")
                        if include_developer_prompt:
                            self.reset_chatgpt_conversation(session_key=session_key)
                        return "I'm receiving too many requests right now. Please wait a moment and send your message again."
                    raise

        except (APITimeoutError, APIConnectionError) as error:
            if include_developer_prompt:
                self.reset_chatgpt_conversation(session_key=session_key)
            _logger.exception(
                "OpenAI network failure for channel %s, session %s: %s",
                self.id, session_key, type(error).__name__,
            )
            return "The chat assistant is temporarily unavailable. Please try again in a moment."
        except APIStatusError as error:
            if include_developer_prompt:
                self.reset_chatgpt_conversation(session_key=session_key)
            _logger.exception(
                "OpenAI API failure for channel %s, session %s: status=%s, request_id=%s, error=%s",
                self.id, session_key, error.status_code, error.request_id, type(error).__name__,
            )
            if error.status_code in (401, 403):
                return "The chat assistant is not configured correctly. Please contact an administrator."
            if error.status_code >= 500:
                return "The chat assistant is temporarily unavailable. Please try again in a moment."
            return "The chat assistant could not process this message. Please try again in a moment."
        except Exception as error:
            if include_developer_prompt:
                self.reset_chatgpt_conversation(session_key=session_key)
            _logger.exception(
                "Unexpected OpenAI integration failure for channel %s, session %s: %s",
                self.id, session_key, type(error).__name__,
            )
            return "Sorry, I'm having trouble responding right now. Please try again in a moment."

    def _prepare_chatgpt_input(self, prompt, attachments=None):
        self.ensure_one()
        attachments = attachments.sudo().exists() if attachments else self.env['ir.attachment']
        if not attachments:
            return prompt

        total_size = sum(attachments.mapped('file_size'))
        if total_size > MAX_CHAT_ATTACHMENTS_TOTAL_BYTES:
            raise ValueError(_("The combined size of attachments must not exceed 50 MB."))

        content = [{
            'type': 'input_text',
            'text': prompt or _('Please review the attached file(s).'),
        }]
        for attachment in attachments:
            extension = '.' + attachment.name.rsplit('.', 1)[-1].lower() if '.' in attachment.name else ''
            mime_type = CHAT_ATTACHMENT_MIME_TYPES.get(extension)
            if not mime_type:
                raise ValueError(_("Only PDF, JPEG, PNG, and WebP files are supported in livechat."))
            if attachment.file_size > MAX_CHAT_ATTACHMENT_BYTES:
                raise ValueError(_("Livechat files must be 10 MB or smaller."))

            encoded_file = base64.b64encode(attachment.raw).decode('ascii')
            data_url = f"data:{mime_type};base64,{encoded_file}"
            if extension == '.pdf':
                content.append({
                    'type': 'input_file',
                    'filename': attachment.name,
                    'file_data': data_url,
                })
            else:
                content.append({
                    'type': 'input_image',
                    'image_url': data_url,
                    'detail': 'auto',
                })
        _logger.info(
            "Preparing OpenAI livechat request with attachments: channel_id=%s count=%s total_bytes=%s",
            self.id,
            len(attachments),
            total_size,
        )
        return content

    @api.model
    def _cron_send_inactivity_followups(self, limit=100):
        config_parameter = self.env['ir.config_parameter'].sudo()
        enabled = str(config_parameter.get_param(
            'chatgpt_assistant_discuss_integration.enable_chatgpt_assistant_response', ''
        )).lower() in {'1', 'true', 'yes', 'on'}
        if not enabled:
            return

        channels = self.sudo().search([
            ('channel_type', '=', 'livechat'),
            ('livechat_active', '=', True),
            ('chatgpt_inactivity_followup_sent', '=', False),
            ('livechat_channel_id.enable_chatgpt_assistant_response_channel', '=', True),
            ('livechat_channel_id.chatgpt_inactivity_timeout', '>', 0),
        ], limit=limit)
        now = fields.Datetime.now()
        partner_chatgpt = self.env.ref('chatgpt_assistant_discuss_integration.partner_chatgpt')
        user_chatgpt = self.env.ref('chatgpt_assistant_discuss_integration.user_chatgpt')

        for channel in channels:
            last_message_at = channel.chatgpt_last_message_at
            if not last_message_at:
                last_message = self.env['mail.message'].sudo().search([
                    ('model', '=', 'discuss.channel'),
                    ('res_id', '=', channel.id),
                    ('message_type', '=', 'comment'),
                ], order='date desc, id desc', limit=1)
                last_message_at = last_message.date if last_message else channel.create_date
                channel.write({'chatgpt_last_message_at': last_message_at})

            timeout = channel.livechat_channel_id.chatgpt_inactivity_timeout
            if not last_message_at or now - last_message_at < timedelta(minutes=timeout):
                continue

            followup = channel._get_inactivity_followup_message(partner_chatgpt)
            if not followup:
                continue

            try:
                channel.with_context(chatgpt_inactivity_followup=True).with_user(user_chatgpt).sudo().message_post(
                    body=Markup(channel._linkify_text(followup)),
                    message_type='comment',
                    subtype_xmlid='mail.mt_comment',
                )
                channel.write({'chatgpt_inactivity_followup_sent': True})
            except Exception:
                _logger.exception("Failed to send inactivity follow-up for livechat channel %s", channel.id)

    def _get_inactivity_followup_message(self, partner_chatgpt):
        self.ensure_one()
        livechat_channel = self.livechat_channel_id
        config_parameter = self.env['ir.config_parameter'].sudo()
        api_key = config_parameter.get_param('chatgpt_assistant_discuss_integration.chatgpt_api_key')
        model = livechat_channel.chatgpt_model or config_parameter.get_param(
            'chatgpt_assistant_discuss_integration.default_model'
        )
        instructions = livechat_channel.chatgpt_instructions or config_parameter.get_param(
            'chatgpt_assistant_discuss_integration.default_instructions'
        )
        inactivity_system_prompt = (
            livechat_channel.chatgpt_inactivity_system_prompt
            or DEFAULT_CHATGPT_INACTIVITY_SYSTEM_PROMPT
        )
        if not api_key or not model or not instructions:
            _logger.error("Cannot generate inactivity follow-up: OpenAI configuration is incomplete for channel %s", self.id)
            return None

        messages = self.env['mail.message'].sudo().search([
            ('model', '=', 'discuss.channel'),
            ('res_id', '=', self.id),
            ('message_type', '=', 'comment'),
        ], order='date desc, id desc', limit=20)
        transcript = []
        for message in reversed(messages):
            content = html2plaintext(message.body or '').strip()
            if content:
                transcript.append({
                    'role': 'assistant' if message.author_id.id == partner_chatgpt.id else 'user',
                    'content': content,
                })
        transcript.append({
            'role': 'user',
            'content': 'Generate one follow-up message for the visitor now.',
        })

        try:
            input_items = [{
                'role': 'developer',
                'content': f"{instructions}\n\n{inactivity_system_prompt}",
            }]
            input_items.extend(transcript)
            response_params = {
                'model': model,
                'input': input_items,
            }
            vector_store_id = self._get_chatgpt_vector_store_id()
            if vector_store_id:
                response_params['tools'] = [{
                    'type': 'file_search',
                    'vector_store_ids': [vector_store_id],
                }]
            _logger.info(
                "Sending OpenAI request: request_type=inactivity_followup channel_id=%s model=%s "
                "transcript_messages=%s",
                self.id, model, len(transcript),
            )
            response = OpenAI(api_key=api_key, timeout=20.0).responses.create(
                **response_params
            )
            self._log_openai_response_usage(response, 'inactivity_followup', model)
            if response.status == 'completed' and response.output_text:
                return response.output_text.strip()
        except Exception:
            _logger.exception("Could not generate an inactivity follow-up for livechat channel %s", self.id)
        return None

    def reset_chatgpt_conversation(self, session_key=None):
        """Reset the ChatGPT conversation(s) for this channel."""
        if session_key:
            try:
                conversation_sessions = json.loads(self.chatgpt_conversation_sessions or '{}')
            except (json.JSONDecodeError, TypeError):
                conversation_sessions = {}
            try:
                prompt_hashes = json.loads(self.chatgpt_conversation_prompt_hashes or '{}')
            except (json.JSONDecodeError, TypeError):
                prompt_hashes = {}
            removed_conversation = conversation_sessions.pop(session_key, None)
            prompt_hashes.pop(session_key, None)
            self.sudo().write({
                'chatgpt_conversation_sessions': json.dumps(conversation_sessions),
                'chatgpt_conversation_prompt_hashes': json.dumps(prompt_hashes),
            })
            if removed_conversation:
                _logger.info(f"Reset ChatGPT conversation {removed_conversation} for session {session_key} in channel {self.id}")
                return True
            _logger.warning(f"No conversation found for session {session_key} in channel {self.id}")
            return False
        else:
            conversation_count = 0
            try:
                conversation_sessions = json.loads(self.chatgpt_conversation_sessions or '{}')
                conversation_count = len(conversation_sessions)
            except (json.JSONDecodeError, TypeError):
                pass
            
            self.sudo().write({
                'chatgpt_conversation_sessions': '{}',
                'chatgpt_conversation_prompt_hashes': '{}',
            })
            
            _logger.info(f"Reset all {conversation_count} ChatGPT conversations for channel {self.id}")
            return True

    def _is_chatgpt_conversation_active(self, session_key):
        """Check if ChatGPT has an active conversation for the given session"""
        if not session_key:
            return False
        try:
            active_conversations = json.loads(self.chatgpt_active_conversations or '{}')
            return active_conversations.get(session_key, False)
        except (json.JSONDecodeError, TypeError):
            return False

    def _mark_chatgpt_conversation_active(self, session_key):
        """Mark a conversation as being actively handled by ChatGPT"""
        if not session_key:
            return
        try:
            active_conversations = json.loads(self.chatgpt_active_conversations or '{}')
            active_conversations[session_key] = True
            self.sudo().write({'chatgpt_active_conversations': json.dumps(active_conversations)})
            _logger.info(f"Marked ChatGPT conversation active for session {session_key} in channel {self.id}")
        except (json.JSONDecodeError, TypeError):
            # If there's an error, start fresh
            self.sudo().write({'chatgpt_active_conversations': json.dumps({session_key: True})})

    def _has_human_operator_participated(self):
        """
        Check if any human operator has already sent messages in this conversation.
        Returns True if a human operator has ever written a message in this channel.
        Optimized to return quickly once a human operator is found.
        """
        if self.channel_type != 'livechat':
            return False
            
        partner_chatgpt = self.env.ref("chatgpt_assistant_discuss_integration.partner_chatgpt")
        
        # Search for messages from human operators (users with livechat groups, excluding ChatGPT)
        # Order by date DESC to check most recent messages first
        human_operator_messages = self.env['mail.message'].search([
            ('res_id', '=', self.id),
            ('model', '=', 'discuss.channel'),
            ('author_id', '!=', partner_chatgpt.id),
            ('message_type', '=', 'comment'),
        ], order='date desc')
        
        # Check if any of these messages are from users with operator permissions
        for message in human_operator_messages:
            if message.author_id and message.author_id.user_ids:
                user = message.author_id.user_ids[0]  # Get the first user associated with this partner
                if (user.has_group('im_livechat.im_livechat_group_user') or 
                    user.has_group('im_livechat.im_livechat_group_manager')):
                    _logger.info(f"Found human operator message from user {user.name} in channel {self.id} - ChatGPT will not respond")
                    return True
        
        _logger.debug(f"No human operator messages found in channel {self.id} - ChatGPT may respond")
        return False

    def _should_chatgpt_respond(self, msg_vals):
        """
        Determine if ChatGPT should respond based on operator availability and conversation state.
        
        Logic:
        1. If a human operator has ever participated in this conversation -> ChatGPT never responds
        2. If no human operators are available -> ChatGPT responds
        3. If ChatGPT conversation is already active -> ChatGPT continues responding
        4. If human operators are available AND no active ChatGPT conversation -> ChatGPT stays silent
        """
        if self.channel_type != 'livechat' or not self.livechat_channel_id:
            return False
            
        # MOST IMPORTANT: If a human operator has ever participated, ChatGPT should never respond
        if self._has_human_operator_participated():
            session_key = self._get_session_key(msg_vals)
            _logger.debug(f"Human operator has participated in channel {self.id}, session {session_key}. ChatGPT will not respond.")
            return False
            
        # Check if there are available human operators
        livechat_channel = self.env['im_livechat.channel'].browse(self.livechat_channel_id.id)
        user_chatgpt_ref = self.env.ref("chatgpt_assistant_discuss_integration.user_chatgpt")
        available_operators = livechat_channel.available_operator_ids.filtered(lambda u: u.id != user_chatgpt_ref.id)
        has_available_operators = len(available_operators) > 0
        
        # Check if ChatGPT conversation is already active for this session
        session_key = self._get_session_key(msg_vals)
        chatgpt_conversation_active = self._is_chatgpt_conversation_active(session_key)
        
        # ChatGPT should respond if:
        # 1. No human operators are available, OR
        # 2. ChatGPT conversation is already active (continue until human takes over)
        should_respond = not has_available_operators or chatgpt_conversation_active
        
        _logger.debug(f"ChatGPT response decision for session {session_key}: "
                     f"has_operators={has_available_operators}, "
                     f"conversation_active={chatgpt_conversation_active}, "
                     f"should_respond={should_respond}")
        
        return should_respond

    def _handoff_conversation_to_human(self, session_key):
        """Hand off a ChatGPT conversation to a human operator"""
        if not session_key:
            return
        try:
            active_conversations = json.loads(self.chatgpt_active_conversations or '{}')
            if session_key in active_conversations:
                active_conversations.pop(session_key)
                self.sudo().write({'chatgpt_active_conversations': json.dumps(active_conversations)})
                _logger.info(f"Handed off ChatGPT conversation to human for session {session_key} in channel {self.id}")
                
                # Optionally, reset the ChatGPT conversation after a handoff.
                # self.reset_chatgpt_conversation(session_key=session_key)
        except (json.JSONDecodeError, TypeError):
            _logger.error(f"Error during conversation handoff for session {session_key} in channel {self.id}")
