// Admin: user CRUD and password reset. (Users are deactivated rather than deleted.)

import { get, post, patch } from '/static/js/api.js';
import { h, clear } from '/static/js/util.js';
import { field, action, table, section } from '/static/js/admin_ui.js';

const ROLES = [['operator', 'Operator'], ['admin', 'Admin']];

export async function mountUsers(root) {
  async function render() {
    const users = await get('/api/users');
    clear(root);
    const rows = users.map((u) => {
      const display = h('input', { value: u.display_name || '' });
      const role = h('select', null, ROLES.map(([v, l]) => h('option', { value: v, selected: v === u.role }, l)));
      const pw = h('input', { type: 'password', placeholder: 'New password', autocomplete: 'new-password' });
      return h('tr', null, h('td', null, u.callsign, u.active ? '' : h('span.muted', null, ' (inactive)')),
        h('td', null, display), h('td', null, role),
        h('td', null, pw, h('button', { type: 'button', onclick: action(async () => {
          if (!pw.value) throw new Error('Enter a new password first');
          await patch(`/api/users/${u.id}`, { password: pw.value });
          pw.value = '';
        }, 'Password reset') }, 'Reset')),
        h('td.rowactions', null,
          h('button.primary', { type: 'button', onclick: action(async () => {
            await patch(`/api/users/${u.id}`, { display_name: display.value.trim() || null, role: role.value });
            await render();
          }, 'Saved') }, 'Save'),
          h('button', { type: 'button', onclick: action(async () => {
            await patch(`/api/users/${u.id}`, { active: !u.active });
            await render();
          }) }, u.active ? 'Deactivate' : 'Reactivate')));
    });
    const f = {
      callsign: field('Callsign', { required: true }),
      name: field('Display name'),
      role: field('Role', { type: 'select', value: 'operator', options: ROLES }),
      pw: field('Password', { type: 'password', autocomplete: 'new-password' }),
    };
    root.append(section('Users', table(['Callsign', 'Display name', 'Role', 'Password', ''], rows)),
      section('Add user', h('div.formgrid', null, f.callsign, f.name, f.role, f.pw),
        h('button.primary', { type: 'button', onclick: action(async () => {
          await post('/api/users', {
            callsign: f.callsign.input.value.trim(), password: f.pw.input.value,
            display_name: f.name.input.value.trim() || null, role: f.role.input.value,
          });
          await render();
        }, 'User created') }, 'Create')));
  }
  await render();
}
