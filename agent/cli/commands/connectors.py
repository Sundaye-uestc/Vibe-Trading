"""Shared console formatting for portfolio cash details."""
from __future__ import annotations

from cli.commands import common


def _print_balance_details(rows: list[dict[str, common.Any]]) -> None:
    """Print broker cash legs and financing in each reported currency."""
    cell = lambda value: "—" if value is None else common.rich_escape(str(value))  # noqa: E731
    for row in rows:
        if not row.get("cash_infos") and all(row.get(key) is None for key in (
            "max_finance_amount", "remaining_finance_amount"
        )):
            continue
        currency = cell(row.get("currency"))
        common.console.print(f"Cash and financing · {currency}")
        if row.get("max_finance_amount") is not None or row.get("remaining_finance_amount") is not None:
            common.console.print(f"Financing limit  {cell(row.get('max_finance_amount'))} {currency} · "
                                 f"Remaining financing  {cell(row.get('remaining_finance_amount'))} {currency}")
        table = common.Table(box=common.box.SIMPLE_HEAVY)
        legs = row.get("cash_infos") or []
        fields = [("Currency", "currency"), ("Balance", "balance"), ("Available", "available_cash"),
                  ("Withdrawable", "withdraw_cash"), ("Frozen", "frozen_cash"), ("Settling", "settling_cash")]
        columns = [(name, key) for name, key in fields if any(key in leg for leg in legs)]
        for name, _ in columns:
            table.add_column(name)
        for cash in legs:
            table.add_row(*(cell(cash.get(key)) for _, key in columns))
        if table.row_count:
            common.console.print(table)


def _print_check_scope(profile, report):
    """Print only the strength of the completed check."""
    if profile.transport == "remote_mcp":
        message = "Local authorization found. Broker access unverified."
    else:
        message = {
            "account_checked": "Account read succeeded.",
            "positions_checked": "Positions read succeeded.",
            "sandbox_positions_checked": "Sandbox positions only. Live access unverified.",
            "setup_checked": "Local setup checked. Account access unverified.",
            "connected": "Connection check passed.",
        }.get(report.get("connection_state"), "Check completed. Account access unverified.")
    common.console.print(message + " Order access unverified.")


def cmd_connector_check(
    profile_id: common.Optional[str] = None,
    *,
    connection_id: str | None = None,
    host: str | None = None,
    port: int | None = None,
    client_id: int | None = None,
    account: str | None = None,
) -> int:
    """Check selected or explicit trading connector profile.

    Args:
        profile_id: Profile to check, or None to use the selected profile.
        connection_id: Optional saved connection ID.
        host: Optional host override for a local gateway.
        port: Optional gateway port override.
        client_id: Optional broker client ID override.
        account: Optional account override.

    Returns:
        Success exit code when the profile is ready, or failure on an exception or non-ready report.
    """
    from src.trading.service import check_connection
    from src.trading.verification import ConnectionChanged, _gateway_override, bound_check, diagnostic_summary

    options = _read_options(connection_id, host, port, client_id, account)
    try:
        profile, report = bound_check(check_connection, _profile_id(profile_id), **options)
        summary = diagnostic_summary(profile, report)
    except ConnectionChanged as exc:
        common.console.print(common.rich_escape(str(exc)))
        return common.EXIT_RUN_FAILED
    except Exception:
        common.console.print("[red]Connector check failed. Check the profile and saved connection settings.[/red]")
        return common.EXIT_RUN_FAILED

    title = f"Trading Connector: {profile.id}"
    if summary["status"] != "ok":
        common.console.print(common.rich_escape(title))
        reason = summary["error_code"] or summary["connection_state"]
        if (profile.transport == "remote_mcp" and summary["configured"] is True
                and not summary["error_code"] and report.get("status") == "not_authorized"
                and report.get("oauth_token_present") is False):
            reason = "not_authorized"
        hint = {
            "not_authorized": "Complete OAuth authorization and retry.",
            "openalgo_mode_unconfirmed": "Check the OpenAlgo analyzer mode and retry with the server mode unchanged.",
        }.get(reason, "Check the endpoint, credentials and SDK.")
        common.console.print(f"[red]Connector check failed ({reason}). {hint}[/red]")
        return common.EXIT_RUN_FAILED

    if _gateway_override(profile, options):
        common.console.print("Temporary gateway override. Run without overrides to check the saved settings.")
    if profile.transport == "local_tws":
        table = common.Table(title=title, box=common.box.SIMPLE_HEAVY, show_lines=False)
        table.add_column("Endpoint")
        table.add_column("Profile")
        table.add_column("Address")
        table.add_column("State")
        for row in report.get("ports", []):
            open_state = "[green]open[/green]" if row.get("open") else "[dim]closed[/dim]"
            table.add_row(
                str(row.get("label")),
                str(row.get("profile")),
                f"{row.get('host')}:{row.get('port')}",
                open_state,
            )
        common.console.print(table)
        target = report.get("target", {})
        target_state = "open" if target.get("open") else "closed"
        common.console.print(f"Target: [bold]{target.get('host')}:{target.get('port')}[/bold] ({target_state})")
        sdk = report.get("sdk", {})
        if not sdk.get("installed"):
            common.console.print("[yellow]IBKR requires a compatible SDK:[/yellow] pip install 'ib_async>=2.1'")
    else:
        table = common.Table(title=title, box=common.box.SIMPLE_HEAVY, show_lines=False)
        table.add_column("Field", style="cyan")
        table.add_column("Value")
        table.add_row("Connector", profile.connector)
        _warn_paper_reads({"paper_reads_unverified": profile.paper_reads_unverified})
        table.add_row("Profile environment", profile.environment)
        table.add_row("Transport", profile.transport)
        if profile.transport == "broker_sdk":
            from src.trading.onboarding import onboarding_for_profile

            if summary["configured"] is not None:
                table.add_row("Configured", "yes" if summary["configured"] else "no")
            if summary["connection_state"]:
                table.add_row("Connection", summary["connection_state"])
            if summary["sdk_installed"] is not None:
                package = onboarding_for_profile(profile).dependency or "SDK"
                table.add_row(common.rich_escape(package), "installed" if summary["sdk_installed"] else "missing")
            if type(report.get("tap")) is bool:
                table.add_row("TAP", "enabled" if report["tap"] else "disabled")
        elif profile.transport == "remote_mcp":
            table.add_row("Configured", "yes")
            table.add_row("OAuth token", "present")
        if profile.transport == "remote_mcp" or report.get("capabilities"):
            table.add_row("Declared capabilities", common.rich_escape(", ".join(profile.capabilities)))
        common.console.print(table)

    _print_check_scope(profile, summary)
    return common.EXIT_SUCCESS


def _dispatch_connector(args: common.argparse.Namespace) -> int:
    """Use the verified reader for checks and retain the existing live-order CLI."""
    if args.connector_command == "check":
        return cmd_connector_check(args.profile, host=args.host, port=args.port,
                                   client_id=args.client_id, account=args.account,
                                   **({"connection_id": args.connection_id} if args.connection_id else {}))
    if args.connector_command == "orders":
        return cmd_connector_orders(args.profile, include_executions=args.include_executions,
                                    account=args.account, port=args.port, host=args.host, client_id=args.client_id,
                                    execution_cursor=getattr(args, "execution_cursor", None),
                                    symbol=getattr(args, "symbol", None), connection_id=getattr(args, "connection_id", None))
    from cli._legacy import _dispatch_connector as other
    return other(args)


def _read_options(connection_id, host, port, client_id, account):
    """Keep omitted gateway flags out of a named connection's credential fields."""
    options = dict(host=host, port=port, client_id=client_id, account=account)
    if connection_id is None:
        return options
    return {"connection_id": connection_id, **{k: v for k, v in options.items() if v is not None}}


def _profile_id(value: common.Optional[str]) -> common.Optional[str]:
    """Normalize an optional connector profile id."""
    if value is None:
        return None
    text = value.strip().lower()
    return text or None


def _warn_paper_reads(result):
    if result.get("paper_reads_unverified"):
        common.console.print("[yellow]Paper orders only. Broker reads can include real balances and orders. "
                             "Portfolio excludes this profile.[/yellow]")


def _print_connector_balances(result: dict[str, common.Any]) -> int:
    """Render the ``balances`` list returned by ``broker_sdk`` connectors."""
    cell = lambda v: "" if v is None else str(v)  # noqa: E731
    rows = result.get("balances", [])
    if any("asset" in row for row in rows):
        table = common.Table(
            title=f"Asset Balances · {result.get('profile_id')}",
            caption=f"{len(rows)} non-zero balances",
            box=common.box.SIMPLE_HEAVY,
            show_lines=False,
        )
        table.add_column("Asset")
        table.add_column("Free", justify="right")
        table.add_column("Locked", justify="right")
        table.add_column("Total", justify="right")
        for row in rows:
            table.add_row(cell(row.get("asset")), cell(row.get("free")), cell(row.get("used")), cell(row.get("total")))
        common.console.print(table)
        return common.EXIT_SUCCESS
    table = common.Table(title=f"Account Balances · {result.get('profile_id')}", box=common.box.SIMPLE_HEAVY, show_lines=False)
    table.add_column("Currency")
    table.add_column("Net Assets", justify="right")
    table.add_column("Total Cash", justify="right")
    table.add_column("Buy Power", justify="right")
    table.add_column("Init Margin", justify="right")
    table.add_column("Maint Margin", justify="right")
    for row in rows:
        table.add_row(
            cell(row.get("currency")),
            cell(row.get("net_assets")),
            cell(row.get("total_cash")),
            cell(row.get("buy_power")),
            cell(row.get("init_margin")),
            cell(row.get("maintenance_margin")),
        )
    common.console.print(table)
    _print_balance_details(rows)
    return common.EXIT_SUCCESS


def _read_failed(result):
    """Keep an authorization or mapping failure distinct from a successful empty read."""
    if result.get("status") == "ok" and not result.get("mapping_error"):
        return False
    reason = result.get("error") or result.get("mapping_error") or "Unexpected response. Check the connection and retry."
    common.console.print(str(reason), style="red", markup=False)
    return True


def cmd_connector_orders(
    profile_id: common.Optional[str] = None,
    *,
    host: str | None = None,
    port: int | None = None,
    client_id: int | None = None,
    account: str | None = None,
    include_executions: bool = False,
    execution_cursor: str | None = None,
    symbol: str | None = None,
    connection_id: str | None = None,
) -> int:
    """Print open orders from a connector profile.

    Args:
        profile_id: Profile ID, or None to use the default.
        host: Optional local gateway host.
        port: Optional local gateway port.
        client_id: Optional broker client ID.
        account: Optional account override.
        symbol: Optional Binance spot pair filter.
        connection_id: Optional saved connection binding.
        execution_cursor: Trading 212 next_page_path for a subsequent page.
        include_executions: Whether to request executions alongside open orders from the connector.

    Returns:
        Success exit code after printing open orders or an empty result, or failure if the broker
        read fails.
    """
    from src.trading.service import get_open_orders

    try:
        result = get_open_orders(
            _profile_id(profile_id),
            include_executions=include_executions,
            **({"execution_cursor": execution_cursor} if execution_cursor is not None else {}),
            symbol=symbol,
            **_read_options(connection_id, host, port, client_id, account),
        )
    except Exception as exc:  # noqa: BLE001
        common.console.print(f"[red]Connector orders failed:[/red] {exc}")
        return common.EXIT_RUN_FAILED
    _warn_paper_reads(result)
    if _read_failed(result):
        return common.EXIT_RUN_FAILED
    if result.get("connector") == "robinhood":
        from src.tools.redaction import RESULT_SINK, redact_payload
        from src.trading.connectors.robinhood.mcp import RobinhoodShapeError, direct_read

        if include_executions:
            common.console.print("Robinhood returns broker order records only. Omit --include-executions.")
            return common.EXIT_RUN_FAILED
        try:
            report = direct_read(result, "orders")
        except RobinhoodShapeError as exc:
            common.console.print(str(exc), markup=False)
            return common.EXIT_RUN_FAILED
        common.console.print("Robinhood order records. Open status and individual fills are unverified.")
        common.console.print_json(data=redact_payload(report, sink=RESULT_SINK))
        return common.EXIT_SUCCESS
    orders = result.get("open_orders")
    if not isinstance(orders, list) or any(not isinstance(row, dict) or not row for row in orders):
        common.console.print("[red]Missing or malformed open orders. Check the connector response.[/red]")
        return common.EXIT_RUN_FAILED
    if result.get("paper_guard") == "simulated_locally":
        common.console.print("Local simulation only. Receipts stay pending until cancelled. No fills or expiry.")
        for row in orders:
            common.console.print(str(row["order_id"]), markup=False, highlight=False)
            fields = ("symbol", "side", "order_type", "quantity", "limit_price", "created_at")
            common.console.print(" · ".join(str(row[k]) for k in fields if row.get(k) is not None), markup=False)
        if not orders:
            common.console.print("No pending local orders.")
        return common.EXIT_SUCCESS
    if result.get("openalgo_mode"):
        source = "Analyzer sandbox" if result["openalgo_mode"] == "analyze" else "live broker"
        common.console.print(f"OpenAlgo · {source} · today's book only")
    if symbol:
        common.console.print("Binance spot · " + common.rich_escape(symbol))
    if not orders:
        common.console.print("[dim]No open orders returned.[/dim]")
    else:
        _print_open_orders(result, orders)
    if result.get("execution_scope") in {"dhan_today", "zerodha_today", "shoonya_today"}:
        broker = result["connector"].capitalize()
        common.console.print(f"{broker} · today’s orders and fills only. Paper reads can use a live account.")
    if result.get("execution_scope") == "longbridge_today":
        common.console.print("Longbridge · today’s orders and fills only. The token may select a live account.")
    if include_executions:
        if result.get("execution_scope") == "etoro_closed_trades":
            rows = result.get("history")
            if not isinstance(rows, list):
                common.console.print("[red]Closed trade history unavailable.[/red]")
                return common.EXIT_RUN_FAILED
            common.console.print(f"Closed trades · one page since {result['history_min_date']} UTC. "
                                 "Each row describes a closed position. Individual fills are unavailable.")
            for row in rows:
                common.console.print(" · ".join(f"{k}={v}" for k, v in row.items()), markup=False, highlight=False)
            if not rows:
                common.console.print("No closed trades returned on this page.")
            return common.EXIT_SUCCESS
        if result.get("execution_scope") == "trading212_page":
            common.console.print("Trading 212 · one history page. Use fill_quantity for each trade. "
                                 "filled_quantity is cumulative for the order.")
            if result["next_page_path"]:
                common.console.print("More history available. Repeat with the same connection and add")
                common.console.print(f"--execution-cursor '{result['next_page_path']}'", markup=False,
                                     highlight=False, soft_wrap=True)
            else:
                common.console.print("Last history page.")
        if result.get("execution_scope") == "kis_order_totals":
            common.console.print("KIS · today in Korea time. Count filled_quantity once per order, "
                                 "including partial orders also listed as open. price is the order price.")
        if result.get("execution_scope") == "okx_recent_fills":
            common.console.print("OKX · individual fills over the last three days. "
                                 "Execution and record times are UTC milliseconds.")
        if result.get("execution_scope") == "ibkr_session_fills":
            common.console.print("IBKR · TWS Trade Log window or current Gateway trading day. "
                                 "Only the latest returned correction per execution is shown.")
        toss_totals = result.get("execution_scope") == "toss_order_totals"
        if toss_totals:
            if result.get("closed_orders"):
                _print_execution_activity(result["closed_orders"], title="Toss · closed orders")
            common.console.print("Toss · cumulative fills per order, including open partial fills. "
                                 "Zero-fill orders appear only in order history.")
        if result.get("execution_scope") == "upbit_order_totals":
            common.console.print("Upbit · cumulative fills per order, including open partial fills and closed "
                                 "orders created in the last seven days. Individual trades are unavailable here.")
        rows = result.get("executions")
        if not isinstance(rows, list) or any(not isinstance(row, dict) or not row for row in rows):
            common.console.print("[red]Execution history unavailable from this connector.[/red]")
            return common.EXIT_RUN_FAILED
        if rows:
            _print_execution_activity(rows, title="Toss · cumulative fills" if toss_totals else None)
        elif result.get("execution_scope") == "trading212_page":
            common.console.print("No trades on this page.")
        else:
            common.console.print("[dim]No recent execution records returned.[/dim]")
    return common.EXIT_SUCCESS


def _print_execution_activity(rows, *, title=None):
    """Keep per-fill fields distinct from aggregate closed-order fields."""
    table = common.Table(title=title or "Recent activity · fills or closed orders", box=common.box.SIMPLE_HEAVY)
    table.add_column("Symbol")
    table.add_column("Side")
    table.add_column("Broker fields")
    fields_to_show = (
        "status", "order_type", "requested_funds", "executed_funds", "filled_quantity", "filled_qty", "filled_avg_price", "executed_quantity", "filled",
        "average_filled_price", "filled_amount", "filled_at", "commission", "tax",
        "fill_id", "executed_at", "fill_quantity", "avg_fill_price", "fill_qty", "fill_price", "shares", "qty", "quantity", "volume", "price",
        "currency", "fee", "fee_currency", "bill_id", "instrument_type", "time", "record_time", "trade_done_at", "create_time", "created_at", "submitted_at",
        "exchange", "timestamp", "average_price", "trade_value", "trigger_price",
        "order_date", "ordered_at", "remaining_quantity",
        "exec_id", "superseded_exec_ids", "deal_id", "trade_id", "order_id",
    )
    for row in rows:
        contract = row.get("contract") or {}
        symbol = contract.get("local_symbol") or contract.get("symbol") or row.get("symbol") or row.get("code")
        fields = [
            f"{key}={row[key]}" for key in fields_to_show if row.get(key) not in (None, "")
        ]
        table.add_row(common.rich_escape(str(symbol or "—")),
                      common.rich_escape(_enum_text(row.get("side") or row.get("trd_side") or row.get("action"))),
                      common.rich_escape(" · ".join(fields)))
    common.console.print(table)


def _print_open_orders(result, orders):
    if result.get("openalgo_mode"):
        _print_execution_activity(orders, title="OpenAlgo · working orders")
        return
    if result.get("connector") == "etoro":
        table = common.Table(title="eToro · direct portfolio orders", box=common.box.SIMPLE_HEAVY)
        for heading in ("Order ID", "Instrument ID", "Order list", "Status", "Details"):
            table.add_column(heading)
        for row in orders:
            fields = [common.rich_escape(str(row[k])) if row.get(k) is not None else "—"
                      for k in ("order_id", "instrument_id", "order_kind", "status")]
            details = " · ".join(f"{k}={row[k]}" for k in ("direction", "units", "rate", "amount", "leverage") if k in row)
            table.add_row(*fields, common.rich_escape(details))
        common.console.print(table)
        return
    if result.get("connector") in {"tiger", "futu", "alpaca"}:
        table = common.Table(title=f"Open Orders · {result.get('profile_id')}", box=common.box.SIMPLE_HEAVY)
        keys = ("order_id", "symbol", "action", "order_type", "status", "quantity", "filled", "limit_price", "currency", "reserved_usd")
        if result["connector"] == "futu":
            keys = ("order_id", "code", "trd_side", "order_type", "order_status", "qty", "dealt_qty", "price", "currency", "reserved_usd")
        elif result["connector"] == "alpaca":
            keys = ("order_id", "symbol", "side", "order_type", "status", "quantity", "filled_qty", "limit_price", "currency", "reserved_usd")
        keys += ("pending_sell_qty",)
        for heading in ("ID", "Symbol", "Side", "Type", "Status", "Qty", "Filled", "Limit", "CCY", "Reserved USD", "Sell left"):
            table.add_column(heading)
        for row in orders:
            table.add_row(*[common.rich_escape(str(row[k])) if row.get(k) is not None else "—" for k in keys])
        common.console.print(table)
        common.console.print("US stock limits reserve USD for buys and shares for sells. Live checks require the total shares to be held.")
        return
    if result.get("connector") == "mt5":
        table = common.Table(title=f"MT5 · {result.get('profile_id')}", box=common.box.SIMPLE_HEAVY)
        for heading in ("Ticket", "Symbol", "Type", "Lots left", "Order price", "Reserved USD"):
            table.add_column(heading)
        for row in orders:
            table.add_row(*[
                common.rich_escape(str(row[key])) if row.get(key) is not None else "—"
                for key in ("order_id", "symbol", "order_label", "volume_current", "price_open", "reserved_usd")
            ])
        common.console.print(table)
        common.console.print("Reserved USD estimates gross exposure. An unpriced order blocks new live submissions.")
        return
    table = common.Table(title=f"Open Orders · {result.get('profile_id')}", box=common.box.SIMPLE_HEAVY, show_lines=False)
    table.add_column("Account")
    table.add_column("Symbol")
    table.add_column("Action")
    table.add_column("Type")
    table.add_column("Qty", justify="right")
    table.add_column("Limit", justify="right")
    table.add_column("Status")
    for row in orders:
        contract = row.get("contract") or {}
        order = row.get("order") or row
        # IBKR nests status as ``{"status": {"status": ...}}``; broker_sdk
        # connectors (Alpaca, …) return it as a plain string on the flat row.
        raw_status = row.get("status")
        status_text = raw_status.get("status") if isinstance(raw_status, dict) else raw_status
        table.add_row(
            str(order.get("account") or ""),
            str(contract.get("local_symbol") or contract.get("symbol") or order.get("symbol") or ""),
            _enum_text(order.get("action") or order.get("side") or ""),
            _enum_text(order.get("order_type") or ""),
            str(order.get("total_quantity") or order.get("quantity") or ""),
            str(order.get("limit_price") or ""),
            _enum_text(status_text or ""),
        )
    common.console.print(table)


def _enum_text(value: common.Any) -> str:
    """Render ``OrderSide.BUY``-style enum reprs as ``BUY``."""
    text = str(value or "")
    match = common.re.fullmatch(r"([A-Z][A-Za-z0-9_]*)\.([A-Z][A-Z0-9_]*)", text)
    if match and any(ch.islower() for ch in match.group(1)):
        return match.group(2)
    return text
