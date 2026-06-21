"""Meraki SDK wrapper. The API key is supplied per-instance from the request
header — no env-var fallback. Each request creates a fresh MerakiClient with
the user's session key, validated at login time."""
from __future__ import annotations

import time
from collections import Counter
from typing import Any, Callable, Dict, Iterable, Optional, Tuple

import meraki

try:
    from meraki.exceptions import APIError as MerakiApiError
except Exception:
    MerakiApiError = getattr(meraki, "APIError", None)

if MerakiApiError is None:
    class MerakiApiError(Exception):
        pass


class MerakiError(Exception):
    pass


class MerakiClient:
    def __init__(self, api_key: str):
        if not api_key:
            raise MerakiError("API key is required")
        try:
            self.dashboard = meraki.DashboardAPI(
                api_key=api_key,
                suppress_logging=True,
            )
        except Exception as e:
            raise MerakiError(f"Could not initialize dashboard client: {e}") from e

    def validate(self) -> bool:
        """Hit /organizations as a cheap auth check. Raises if the key is bad."""
        self.list_organizations()
        return True

    def list_organizations(self):
        orgs = []
        try:
            for org in self.dashboard.organizations.getOrganizations():
                orgs.append({"id": org["id"], "name": org["name"]})
        except MerakiApiError as e:
            raise MerakiError(f"Invalid API key: {e}") from e
        except Exception as e:
            raise MerakiError(f"Could not reach dashboard API: {e}") from e
        return sorted(orgs, key=lambda org: org["name"].lower())

    def list_switch_networks(self, organization_id: str):
        out = []
        try:
            networks = self.dashboard.organizations.getOrganizationNetworks(
                organization_id, total_pages="all")
        except MerakiApiError as e:
            raise MerakiError(f"Failed to list networks for organization {organization_id}: {e}") from e
        for n in networks:
            if "switch" not in n.get("productTypes", []):
                continue
            out.append({"id": n["id"], "name": n["name"],
                        "organization_id": organization_id,
                        "product_types": n.get("productTypes", [])})
        return out

    def organization_overview(self, organization_id: str):
        """Build a read-only organization health summary for the UI."""
        try:
            organizations = self.list_organizations()
        except MerakiError:
            organizations = []
        organization = next(
            (org for org in organizations if str(org["id"]) == str(organization_id)),
            {"id": organization_id, "name": organization_id},
        )

        networks = self._required_call(
            "networks",
            lambda: self.dashboard.organizations.getOrganizationNetworks(
                organization_id, total_pages="all"),
        )
        devices, devices_error = self._optional_call(
            "devices",
            lambda: self.dashboard.organizations.getOrganizationDevices(
                organization_id, total_pages="all"),
        )
        statuses, statuses_error = self._optional_call(
            "device statuses",
            lambda: self.dashboard.organizations.getOrganizationDevicesStatuses(
                organization_id, total_pages="all"),
        )
        inventory, inventory_error = self._optional_call(
            "inventory",
            lambda: self.dashboard.organizations.getOrganizationInventoryDevices(
                organization_id, total_pages="all"),
        )
        alerts, alerts_error = self._first_optional([
            (
                "assurance alerts",
                lambda: self.dashboard.organizations.getOrganizationAssuranceAlerts(
                    organization_id, total_pages="all"),
            ),
            (
                "assurance alerts overview",
                lambda: self.dashboard.organizations.getOrganizationAssuranceAlertsOverview(
                    organization_id),
            ),
            (
                "assurance alerts by network",
                lambda: self.dashboard.organizations.getOrganizationAssuranceAlertsOverviewByNetwork(
                    organization_id),
            ),
        ])
        licenses, licenses_error = self._first_optional([
            (
                "license overview",
                lambda: self.dashboard.organizations.getOrganizationLicensesOverview(
                    organization_id),
            ),
            (
                "licenses",
                lambda: self.dashboard.organizations.getOrganizationLicenses(
                    organization_id, total_pages="all"),
            ),
            (
                "license state",
                lambda: self.dashboard.organizations.getOrganizationLicenseState(
                    organization_id),
            ),
        ])

        return self._summarize_overview(
            organization,
            networks or [],
            devices or [],
            statuses or [],
            inventory or [],
            alerts,
            alerts_error,
            licenses,
            licenses_error,
            {
                "devices": devices_error,
                "device_statuses": statuses_error,
                "inventory": inventory_error,
            },
        )

    def _required_call(self, label: str, fn: Callable[[], Any]):
        try:
            return fn()
        except MerakiApiError as e:
            raise MerakiError(f"Failed to load {label}: {e}") from e
        except Exception as e:
            raise MerakiError(f"Failed to load {label}: {e}") from e

    def _optional_call(self, label: str, fn: Callable[[], Any]) -> Tuple[Any, Optional[str]]:
        try:
            return fn(), None
        except AttributeError:
            return None, f"{label} endpoint is not available in this Meraki SDK"
        except MerakiApiError as e:
            return None, str(e)
        except TypeError as e:
            return None, str(e)
        except Exception as e:
            return None, str(e)

    def _first_optional(self, calls: Iterable[Tuple[str, Callable[[], Any]]]) -> Tuple[Any, Optional[str]]:
        errors = []
        for label, fn in calls:
            value, error = self._optional_call(label, fn)
            if error is None:
                return value, None
            errors.append(error)
        return None, "; ".join(errors) if errors else "Endpoint unavailable"

    def _summarize_overview(
        self,
        organization: dict,
        networks: list,
        devices: list,
        statuses: list,
        inventory: list,
        alerts: Any,
        alerts_error: Optional[str],
        licenses: Any,
        licenses_error: Optional[str],
        optional_errors: Dict[str, Optional[str]],
    ) -> dict:
        network_by_id = {str(n.get("id")): n for n in networks if n.get("id")}
        device_by_serial = {str(d.get("serial")): d for d in devices if d.get("serial")}
        inventory_by_serial = {str(d.get("serial")): d for d in inventory if d.get("serial")}

        network_type_counts = Counter()
        for network in networks:
            product_types = network.get("productTypes") or ["unknown"]
            for product_type in product_types:
                network_type_counts[str(product_type or "unknown")] += 1

        status_counts = Counter()
        product_counts = Counter()
        status_samples = []
        for status in statuses:
            serial = str(status.get("serial") or "")
            merged = {}
            merged.update(inventory_by_serial.get(serial, {}))
            merged.update(device_by_serial.get(serial, {}))
            merged.update(status)
            state = str(status.get("status") or "unknown").lower()
            status_counts[state] += 1
            product = (
                merged.get("productType")
                or merged.get("product")
                or self._product_from_model(merged.get("model"))
            )
            product_counts[str(product or "unknown")] += 1
            status_samples.append({
                "name": merged.get("name") or merged.get("model") or serial or "Unknown device",
                "serial": serial,
                "model": merged.get("model"),
                "network": self._network_name(network_by_id, merged.get("networkId")),
                "status": state,
                "product_type": product or "unknown",
                "lan_ip": merged.get("lanIp"),
                "last_reported_at": status.get("lastReportedAt"),
            })

        status_samples.sort(key=lambda item: {
            "alerting": 0,
            "offline": 1,
            "dormant": 2,
            "unknown": 3,
            "online": 4,
        }.get(item["status"], 3))

        inventory_counts = Counter()
        model_counts = Counter()
        claimed = 0
        for item in inventory:
            if item.get("networkId"):
                claimed += 1
            product = (
                item.get("productType")
                or item.get("product")
                or self._product_from_model(item.get("model"))
            )
            inventory_counts[str(product or "unknown")] += 1
            if item.get("model"):
                model_counts[str(item["model"])] += 1

        alert_items = self._coerce_list(alerts)
        alert_counts = Counter()
        alert_samples = []
        for alert in alert_items:
            severity = str(
                alert.get("severity")
                or alert.get("type")
                or alert.get("category")
                or alert.get("status")
                or "alert"
            ).lower()
            alert_counts[severity] += 1
            alert_samples.append({
                "title": alert.get("title") or alert.get("name") or alert.get("type") or "Dashboard alert",
                "severity": severity,
                "network": alert.get("networkName") or self._network_name(network_by_id, alert.get("networkId")),
                "device": alert.get("deviceName") or alert.get("serial") or alert.get("clientName"),
                "started_at": alert.get("startedAt") or alert.get("occurredAt") or alert.get("ts"),
            })

        license_summary = self._summarize_licenses(licenses, licenses_error)
        online = status_counts.get("online", 0)
        offline = status_counts.get("offline", 0)
        alerting = status_counts.get("alerting", 0)
        dormant = status_counts.get("dormant", 0)
        alert_total = len(alert_items) if alert_items else alerting
        score = max(0, min(100, 100 - offline * 8 - alerting * 5 - dormant * 2 - alert_total * 2))
        if score >= 90:
            posture = "Healthy"
        elif score >= 70:
            posture = "Needs attention"
        else:
            posture = "At risk"

        warnings = []
        for label, error in optional_errors.items():
            if error:
                warnings.append(f"{label}: {error}")
        if alerts_error:
            warnings.append(f"alerts: {alerts_error}")
        if licenses_error:
            warnings.append(f"licenses: {licenses_error}")

        return {
            "organization": organization,
            "generated_at": time.time(),
            "health": {
                "score": score,
                "label": posture,
                "notes": self._health_notes(offline, alerting, dormant, alert_total),
            },
            "summary": {
                "network_count": len(networks),
                "inventory_count": len(inventory),
                "device_status_count": len(statuses),
                "online_count": online,
                "offline_count": offline,
                "alerting_count": alerting,
                "dormant_count": dormant,
                "alert_count": alert_total,
                "license_status": license_summary.get("status"),
            },
            "networks": {
                "total": len(networks),
                "by_product_type": dict(network_type_counts.most_common()),
                "sample": [{
                    "id": n.get("id"),
                    "name": n.get("name") or n.get("id"),
                    "product_types": n.get("productTypes") or [],
                    "time_zone": n.get("timeZone"),
                    "tags": n.get("tags") or [],
                } for n in sorted(networks, key=lambda item: (item.get("name") or "").lower())[:8]],
            },
            "devices": {
                "total": len(statuses),
                "by_status": dict(status_counts.most_common()),
                "by_product_type": dict(product_counts.most_common()),
                "sample": status_samples[:10],
            },
            "inventory": {
                "total": len(inventory),
                "claimed": claimed,
                "unassigned": max(0, len(inventory) - claimed),
                "by_product_type": dict(inventory_counts.most_common()),
                "by_model": dict(model_counts.most_common(8)),
                "sample": [{
                    "name": item.get("name") or item.get("model") or item.get("serial"),
                    "serial": item.get("serial"),
                    "model": item.get("model"),
                    "network": self._network_name(network_by_id, item.get("networkId")),
                    "product_type": item.get("productType") or self._product_from_model(item.get("model")),
                    "claimed_at": item.get("claimedAt"),
                } for item in inventory[:10]],
            },
            "alerts": {
                "available": alerts_error is None,
                "total": len(alert_items),
                "by_severity": dict(alert_counts.most_common()),
                "sample": alert_samples[:8],
                "error": alerts_error,
            },
            "licenses": license_summary,
            "warnings": warnings[:6],
        }

    def _summarize_licenses(self, licenses: Any, error: Optional[str]) -> dict:
        if error:
            return {"available": False, "status": "Unavailable", "error": error}
        if isinstance(licenses, dict):
            status = (
                licenses.get("status")
                or licenses.get("licenseStatus")
                or licenses.get("state")
                or "Available"
            )
            expiration = (
                licenses.get("expirationDate")
                or licenses.get("expiration")
                or licenses.get("expiryDate")
                or licenses.get("coTerminationDate")
            )
            counts = {
                key: value for key, value in licenses.items()
                if isinstance(value, (int, float)) and not isinstance(value, bool)
            }
            return {
                "available": True,
                "status": str(status),
                "expiration_date": expiration,
                "counts": counts,
                "raw": {k: v for k, v in licenses.items() if k in {"licensedDeviceCounts", "counts"}},
                "error": None,
            }
        if isinstance(licenses, list):
            status_counts = Counter(str(item.get("status") or "unknown") for item in licenses if isinstance(item, dict))
            expirations = [
                item.get("expirationDate") or item.get("expiryDate")
                for item in licenses
                if isinstance(item, dict) and (item.get("expirationDate") or item.get("expiryDate"))
            ]
            return {
                "available": True,
                "status": "Available",
                "total": len(licenses),
                "expiration_date": sorted(expirations)[0] if expirations else None,
                "counts": dict(status_counts.most_common()),
                "error": None,
            }
        return {"available": True, "status": "No license data", "error": None}

    @staticmethod
    def _coerce_list(value: Any) -> list:
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
        if isinstance(value, dict):
            for key in ("items", "alerts", "data", "networks", "devices"):
                items = value.get(key)
                if isinstance(items, list):
                    return [item for item in items if isinstance(item, dict)]
        return []

    @staticmethod
    def _network_name(network_by_id: dict, network_id: Optional[str]) -> Optional[str]:
        if not network_id:
            return None
        network = network_by_id.get(str(network_id)) or {}
        return network.get("name") or str(network_id)

    @staticmethod
    def _product_from_model(model: Optional[str]) -> str:
        model = (model or "").upper()
        if model.startswith(("MS", "C9", "CW9")):
            return "switch"
        if model.startswith("MR"):
            return "wireless"
        if model.startswith("MX"):
            return "appliance"
        if model.startswith("MV"):
            return "camera"
        if model.startswith("MT"):
            return "sensor"
        return "unknown"

    @staticmethod
    def _health_notes(offline: int, alerting: int, dormant: int, alerts: int) -> list:
        notes = []
        if offline:
            notes.append(f"{offline} device{'s' if offline != 1 else ''} offline")
        if alerting:
            notes.append(f"{alerting} device{'s' if alerting != 1 else ''} alerting")
        if dormant:
            notes.append(f"{dormant} dormant device{'s' if dormant != 1 else ''}")
        if alerts:
            notes.append(f"{alerts} dashboard alert{'s' if alerts != 1 else ''}")
        if not notes:
            notes.append("No obvious health issues from available data")
        return notes

    def claim_into_network(self, network_id, cloud_id, mode,
                            username=None, password=None, secret=None):
        api_mode = "managed" if mode == "cloud" else "monitored"
        details = [{"name": "device mode", "value": api_mode}]
        if mode == "device":
            if not username or not password:
                raise MerakiError("Device mode requires switch credentials")
            details.append({"name": "username", "value": username})
            details.append({"name": "password", "value": password})
            if secret:
                details.append({"name": "enable password", "value": secret})
        try:
            self.dashboard.networks.claimNetworkDevices(
                network_id, serials=[cloud_id], addAtomically=True,
                detailsByDevice=[{"serial": cloud_id, "details": details}])
        except MerakiApiError as e:
            raise MerakiError(f"Claim failed: {e}") from e

    def update_device_name(self, serial, name):
        try:
            self.dashboard.devices.updateDevice(serial, name=name)
        except MerakiApiError as e:
            raise MerakiError(f"Set name failed: {e}") from e
