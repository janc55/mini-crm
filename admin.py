"""Panel administrativo e importacion de leads desde Excel."""
from flask import Blueprint, flash, redirect, render_template, request, url_for

from auth import requires_role
from models import Backup, User

admin_bp = Blueprint('admin', __name__)


@admin_bp.route('/admin')
@requires_role('admin', 'marketing')
def panel():
    return render_template(
        'admin/panel.html',
        users_count=len(User.all()),
        last_backup=Backup.last(),
    )


@admin_bp.route('/import', methods=['GET', 'POST'])
@requires_role('admin', 'marketing')
def import_leads():
    result = None
    if request.method == 'POST':
        uploaded = request.files.get('archivo')
        if not uploaded or not uploaded.filename:
            flash('Selecciona un archivo Excel (.xlsx).', 'error')
        elif not uploaded.filename.lower().endswith(('.xlsx', '.xlsm')):
            flash(
                'Formato no soportado. Subi un archivo .xlsx o .xlsm '
                '(si es .xls antiguo, guardalo como .xlsx).',
                'error',
            )
        elif request.content_length and request.content_length > 10 * 1024 * 1024:
            flash('El archivo supera el maximo permitido de 10 MB.', 'error')
        else:
            try:
                from lead_import import import_leads as run_import
                from lead_import import parse_excel_rows

                rows = parse_excel_rows(uploaded.stream)
                if not rows:
                    flash('El Excel no contiene filas de leads.', 'warning')
                else:
                    result = run_import(rows)
                    msg = (
                        f"Importacion completada: {result['imported']} importados, "
                        f"{result['skipped_duplicates']} duplicados omitidos"
                    )
                    if result['skipped_invalid']:
                        msg += f", {result['skipped_invalid']} invalidos"
                    msg += '.'
                    flash(msg, 'success' if result['imported'] > 0 else 'warning')
            except ValueError as e:
                flash(str(e), 'error')
            except Exception as e:
                flash(f'Error importando el archivo: {e}', 'error')
    return render_template('admin/import.html', result=result)
