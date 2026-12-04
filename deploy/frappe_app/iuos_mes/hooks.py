app_name = "iuos_mes"
app_title = "IUOS MES"
app_publisher = "IUOS"
app_description = "ERPNext dispatch execution and shop-floor reporting"
app_email = "support@example.invalid"
app_license = "MIT"

extend_doctype_class = {"Job Card": ["iuos_mes.job_card.ManagedJobCard"]}

doc_events = {
    "Job Card": {
        "before_validate": "iuos_mes.job_card.validate",
        "before_update_after_submit": "iuos_mes.job_card.immutable",
        "before_cancel": "iuos_mes.job_card.cancel",
        "on_trash": "iuos_mes.job_card.on_trash",
    },
    "IUOS Dispatch Execution": {
        "before_validate": ["iuos_mes.dispatch.validate", "iuos_mes.assembly_authority.mark_actual"],
        "on_trash": "iuos_mes.dispatch.on_trash",
    },
    "IUOS Assembly Register": {
        event: "iuos_mes.assembly_store.forbid" for event in (
            "before_insert", "before_validate", "before_save", "before_rename",
            "before_cancel", "before_update_after_submit", "on_change", "on_trash")
    },
}

after_install = "iuos_mes.report_locks.install"
after_migrate = "iuos_mes.report_locks.install"
