frappe.ui.form.on("IUOS Dispatch Execution", {
    refresh(frm) {
        if (frm.is_new() || !frm.perm[0]?.write) return;
        const action = {scheduled: "start", running: "complete"}[frm.doc.state];
        if (!action) return;
        const label = action === "start" ? __("Start operation") : __("Complete operation");
        frm.add_custom_button(label, () => {
            const fields = [{
                fieldtype: "Data", fieldname: "occurred_at", label: __("Actual time (ISO 8601 with offset)"),
                reqd: 1, default: new Date().toISOString().replace(/\.\d{3}Z$/, "Z"),
            }];
            if (action === "complete") {
                fields.push({fieldtype: "Int", fieldname: "completed_quantity", label: __("Completed quantity"),
                    reqd: 1, default: 1});
            }
            frappe.prompt(fields, async values => {
                await frappe.call({method: "iuos_mes.api.transition", type: "POST", freeze: true,
                    args: {...values, name: frm.doc.name, modified: frm.doc.modified, action}});
                await frm.reload_doc();
            }, label, label);
        });
    },
});
