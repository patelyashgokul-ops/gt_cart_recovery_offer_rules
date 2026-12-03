import { Component, onWillStart, proxy, useProps } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { standardActionServiceProps } from "@web/webclient/actions/action_plugin";
import { formatMonetary } from "@web/views/fields/formatters";
import { useDebounced } from "@web/core/utils/timing";

export class RecoveryDashboard extends Component {
    static template = "gt_cart_recovery_offer_rules.Dashboard";
    props = useProps({ ...standardActionServiceProps });

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.state = proxy({ data: null, loading: false, error: "", filters: { period: "30d" } });
        this.labels = {
            abandoned: "Abandoned carts", eligible: "Eligible positive episodes", offers: "Recovery offers",
            recovered: "Recovered orders", conversion: "Offer conversion rate", active: "Active offers",
            sent: "Reminders sent", exceptions: "Open exceptions", pending: "Pending reminders",
            failed: "Failed reminders", uncertain: "Uncertain mail outcomes", expiring: "Expiring within 24 hours",
            in_flight: "Protected payment / reconciliation", no_discount: "No-discount episodes",
            payment_exceptions: "Payment review exceptions", margin_exceptions: "Margin protection exceptions",
            retry_exhausted: "Retry-exhausted reminders",
        };
        this.filterLabels = { company_id: "Company", website_id: "Website", rule_id: "Recovery rule", currency_id: "Currency" };
        this.lookup = useDebounced(async (key, term) => {
            try {
                this.state.data.options[key] = await this.orm.call("gt.cart.recovery.dashboard", "get_options", [key, term, this.state.filters]);
            } catch (error) {
                this.state.error = error.data?.message || "Unable to search filter options.";
            }
        }, 300);
        onWillStart(() => this.refresh());
    }

    async refresh() {
        if (this.state.loading) return;
        this.state.loading = true;
        this.state.error = "";
        try {
            this.state.data = await this.orm.call("gt.cart.recovery.dashboard", "get_data", [this.state.filters]);
        } catch (error) {
            this.state.error = error.data?.message || error.message || "Unable to refresh recovery data.";
        } finally {
            this.state.loading = false;
        }
    }

    changeFilter(key, event) {
        const value = event.target.value;
        this.state.filters[key] = key.endsWith("_id") ? (value ? Number(value) : false) : value;
        if (key === "company_id") {
            this.state.filters.website_id = false;
            this.state.filters.rule_id = false;
        }
        if (key === "website_id") this.state.filters.rule_id = false;
    }

    async open(key) {
        if (key === "conversion") key = "cohort_redeemed";
        const action = await this.orm.call("gt.cart.recovery.dashboard", "get_action", [key, this.state.filters]);
        await this.action.doAction(action);
    }

    number(value) {
        return value === null ? "N/A" : new Intl.NumberFormat().format(value);
    }

    money(value, currency) {
        const currencyId = this.state.data.financial.find((row) => row.currency === currency)?.currency_id
            || this.state.data.options.currency_id.find((row) => row.name === currency)?.id;
        return `${formatMonetary(value, { currencyId })} (${currency})`;
    }

    revenueWidth(point) {
        const maximum = Math.max(0, ...this.state.data.trend.filter((row) => row.currency === point.currency).map((row) => row.revenue));
        return `${maximum ? point.revenue / maximum * 100 : 0}%`;
    }

    get cards() {
        return Object.entries(this.labels).filter(([key]) => key in this.state.data.counts).map(([key, label]) => ({
            key, label, value: key === "conversion" && this.state.data.counts[key] !== null
                ? `${this.state.data.counts[key].toFixed(2)}%` : this.number(this.state.data.counts[key]),
        }));
    }
}

registry.category("actions").add("gt_cart_recovery_dashboard", RecoveryDashboard);
