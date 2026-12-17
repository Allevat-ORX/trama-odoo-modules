# -*- coding: utf-8 -*-
"""Envío de hr.expense (Gastos de Sociedad) al Odoo de producción de OnRentX.

Añade el botón "Enviar a Odoo Producción" en el formulario de hr.expense:
crea un hr.expense equivalente en el Odoo de producción vía XML-RPC
(sin recapturar), copia los adjuntos (tickets/CFDI) y deja la referencia
del registro remoto en el gasto local para no duplicar envíos.

Parámetros de sistema (ir.config_parameter) requeridos:
    trama.prod_odoo_url                       p.ej. https://portal.onrentx.app
    trama.prod_odoo_db                        p.ej. bitnami_odoo
    trama.prod_odoo_user                      usuario XML-RPC
    trama.prod_odoo_password                  contraseña XML-RPC
    trama.prod_odoo_expense_product_id        producto de gasto en producción (p.ej. 1476)
    trama.prod_odoo_expense_employee_id       hr.employee por defecto en producción
    trama.prod_odoo_expense_payment_mode      company_account | own_account (por defecto company_account)
    trama.prod_odoo_expense_tax_deductibility non_deductible | deductible_cfdi (por defecto non_deductible)
    trama.prod_odoo_expense_behavior          fixed_recurring | variable_operational | one_off (por defecto fixed_recurring)
"""

import base64
import logging
import xmlrpc.client

from odoo import _, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

P_URL = "trama.prod_odoo_url"
P_DB = "trama.prod_odoo_db"
P_USER = "trama.prod_odoo_user"
P_PASS = "trama.prod_odoo_password"
P_PRODUCT = "trama.prod_odoo_expense_product_id"
P_EMPLOYEE = "trama.prod_odoo_expense_employee_id"
P_PAYMENT_MODE = "trama.prod_odoo_expense_payment_mode"
P_TAX_DEDUCTIBILITY = "trama.prod_odoo_expense_tax_deductibility"
P_BEHAVIOR = "trama.prod_odoo_expense_behavior"


class HrExpenseProductionSync(models.Model):
    _inherit = "hr.expense"

    production_sent = fields.Boolean(
        string="Enviado a Odoo Producción",
        readonly=True,
        copy=False,
        default=False,
    )
    production_expense_id = fields.Integer(
        string="ID Gasto en Odoo Producción",
        readonly=True,
        copy=False,
    )
    production_sent_at = fields.Datetime(
        string="Enviado a Odoo Producción el",
        readonly=True,
        copy=False,
    )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _trama_attachment_b64(att):
        """Devuelve el contenido del adjunto en base64 (str)."""
        raw = getattr(att, "raw", None)
        if raw:
            return base64.b64encode(raw).decode()
        datas = att.datas or b""
        if isinstance(datas, bytes):
            # datas ya viene en base64 (bytes); decodificar a texto ascii
            return datas.decode()
        return datas

    def _trama_send_to_production_config(self):
        params = self.env["ir.config_parameter"].sudo()
        get = params.get_param
        cfg = {
            "url": (get(P_URL) or "").rstrip("/"),
            "db": get(P_DB) or "",
            "user": get(P_USER) or "",
            "password": get(P_PASS) or "",
            "product_id": int(get(P_PRODUCT) or 0),
            "employee_id": int(get(P_EMPLOYEE) or 0),
            "payment_mode": get(P_PAYMENT_MODE) or "company_account",
            "tax_deductibility": get(P_TAX_DEDUCTIBILITY) or "non_deductible",
            "competence_behavior": get(P_BEHAVIOR) or "fixed_recurring",
        }
        faltantes = [k for k in ("url", "db", "user", "password", "product_id") if not cfg[k]]
        if faltantes:
            raise UserError(
                _(
                    "Faltan parámetros de envío a Odoo Producción en "
                    "ir.config_parameter: %s"
                )
                % ", ".join(faltantes)
            )
        return cfg

    def _trama_connect_production(self, cfg):
        common = xmlrpc.client.ServerProxy(cfg["url"] + "/xmlrpc/2/common")
        try:
            uid = common.authenticate(cfg["db"], cfg["user"], cfg["password"], {})
        except Exception as exc:
            raise UserError(_("No se pudo conectar a Odoo Producción: %s") % exc)
        if not uid:
            raise UserError(_("Credenciales XML-RPC rechazadas por Odoo Producción."))
        models_proxy = xmlrpc.client.ServerProxy(cfg["url"] + "/xmlrpc/2/object")
        return uid, models_proxy

    def _trama_production_employee_id(self, cfg, models_proxy, uid):
        """Mapea el empleado local por nombre en producción; si no existe usa el default."""
        emp = self.employee_id
        if emp and emp.name:
            try:
                found = models_proxy.execute_kw(
                    cfg["db"],
                    uid,
                    cfg["password"],
                    "hr.employee",
                    "search",
                    [[("name", "=", emp.name)]],
                    {"limit": 1},
                )
            except Exception:
                found = []
            if found:
                return found[0]
        if cfg["employee_id"]:
            return cfg["employee_id"]
        raise UserError(
            _(
                "No se encontró el empleado '%s' en Odoo Producción y no hay "
                "empleado por defecto configurado (trama.prod_odoo_expense_employee_id)."
            )
            % (emp.name if emp else "")
        )

    # ------------------------------------------------------------------
    # Acción principal
    # ------------------------------------------------------------------
    def action_send_to_production(self):
        cfg = self._trama_send_to_production_config()
        uid, models_proxy = self._trama_connect_production(cfg)
        db = cfg["db"]
        pwd = cfg["password"]

        for expense in self:
            if expense.production_sent:
                raise UserError(
                    _("El gasto '%s' ya fue enviado a Odoo Producción (ID %s).")
                    % (expense.name, expense.production_expense_id)
                )

            employee_id = expense._trama_production_employee_id(cfg, models_proxy, uid)

            vals = {
                "name": expense.name,
                "employee_id": employee_id,
                "product_id": cfg["product_id"],
                "date": fields.Date.to_string(expense.date) if expense.date else fields.Date.context_today(expense).isoformat(),
                "payment_mode": cfg["payment_mode"],
                "tax_deductibility": cfg["tax_deductibility"],
                "expense_behavior": cfg["competence_behavior"],
                "quantity": expense.quantity or 1.0,
                "total_amount_currency": expense.total_amount,
                "description": (
                    (expense.description or "")
                    + _("\n\nOrigen: Trama - Gastos de Sociedad (hr.expense #%s)") % expense.id
                ).strip(),
            }

            try:
                new_id = models_proxy.execute_kw(
                    db, uid, pwd, "hr.expense", "create", [vals]
                )
            except Exception as exc:
                _logger.exception("Error creando hr.expense en Odoo Producción")
                raise UserError(
                    _("No se pudo crear el gasto en Odoo Producción: %s") % exc
                )

            # Copiar adjuntos (tickets / CFDI / XML)
            attachments = self.env["ir.attachment"].sudo().search([
                ("res_model", "=", "hr.expense"),
                ("res_id", "=", expense.id),
            ])
            for att in attachments:
                try:
                    models_proxy.execute_kw(
                        db, uid, pwd, "ir.attachment", "create", [{
                            "name": att.name,
                            "type": "binary",
                            "datas": self._trama_attachment_b64(att),
                            "res_model": "hr.expense",
                            "res_id": new_id,
                            "mimetype": att.mimetype or "application/octet-stream",
                        }],
                    )
                except Exception as exc:
                    _logger.warning(
                        "No se pudo copiar el adjunto %s al gasto remoto %s: %s",
                        att.name, new_id, exc,
                    )

            expense.write({
                "production_sent": True,
                "production_expense_id": new_id,
                "production_sent_at": fields.Datetime.now(),
            })
            expense.message_post(
                body=_(
                    "Gasto enviado a Odoo Producción (hr.expense #%s)."
                ) % new_id
            )

        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Enviado a Odoo Producción"),
                "message": _("Gastos enviados correctamente: %s") % len(self),
                "type": "success",
                "sticky": False,
            },
        }
