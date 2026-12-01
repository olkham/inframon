import json
import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DASHBOARDS_DIR = ROOT / "grafana" / "dashboards"


class TestConfigs(unittest.TestCase):
    def test_compose_files_parse_and_define_expected_services(self) -> None:
        full_compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
        self.assertEqual(
            set(full_compose["services"].keys()),
            {"mosquitto", "influxdb", "ingester", "grafana", "node-agent"},
        )

        dash_compose = yaml.safe_load((ROOT / "docker.dash.yaml").read_text(encoding="utf-8"))
        self.assertEqual(
            set(dash_compose["services"].keys()),
            {"mosquitto", "influxdb", "ingester", "grafana"},
        )

        node_compose = yaml.safe_load((ROOT / "docker.node.yaml").read_text(encoding="utf-8"))
        self.assertEqual(set(node_compose["services"].keys()), {"node-agent"})

        nvidia_override = yaml.safe_load((ROOT / "docker.node.nvidia.yaml").read_text(encoding="utf-8"))
        devices = nvidia_override["services"]["node-agent"]["deploy"]["resources"]["reservations"]["devices"]
        self.assertEqual(devices[0]["driver"], "nvidia")

    def test_influxdb_retention_is_at_least_7_days(self) -> None:
        dash_compose = yaml.safe_load((ROOT / "docker.dash.yaml").read_text(encoding="utf-8"))
        retention = dash_compose["services"]["influxdb"]["environment"]["DOCKER_INFLUXDB_INIT_RETENTION"]
        self.assertIn("30d", retention)

    def test_grafana_provisioning_configs(self) -> None:
        ds = yaml.safe_load(
            (ROOT / "grafana" / "provisioning" / "datasources" / "influxdb.yml").read_text(encoding="utf-8")
        )
        self.assertEqual(ds["datasources"][0]["uid"], "inframonitor-influxdb")
        self.assertEqual(ds["datasources"][0]["jsonData"]["version"], "Flux")

        dash_prov = yaml.safe_load(
            (ROOT / "grafana" / "provisioning" / "dashboards" / "dashboards.yml").read_text(encoding="utf-8")
        )
        self.assertEqual(dash_prov["providers"][0]["options"]["path"], "/var/lib/grafana/dashboards")

    def test_all_dashboards_structure_links_and_non_overlapping_panels(self) -> None:
        expected_files = {
            "server-monitor.json",
            "ram-details.json",
            "storage-details.json",
            "compute-details.json",
            "device-availability.json",
        }
        actual_files = {p.name for p in DASHBOARDS_DIR.glob("*.json")}
        self.assertEqual(actual_files, expected_files)

        seen_uids: set[str] = set()
        for path in sorted(DASHBOARDS_DIR.glob("*.json")):
            dashboard = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(dashboard["time"], {"from": "now-7d", "to": "now"}, path.name)
            self.assertNotIn(dashboard["uid"], seen_uids, f"Duplicate UID in {path.name}")
            seen_uids.add(dashboard["uid"])
            self.assertIn("inframonitor", dashboard["tags"], path.name)
            self.assertTrue(
                any(lnk.get("type") == "dashboards" and "inframonitor" in lnk.get("tags", []) for lnk in dashboard["links"]),
                f"Expected cross-dashboard link in {path.name}",
            )

            panels = dashboard["panels"]
            panel_ids = [p["id"] for p in panels]
            self.assertEqual(len(panel_ids), len(set(panel_ids)), f"Panel IDs must be unique in {path.name}")

            for panel in panels:
                self.assertEqual(panel["datasource"]["uid"], "inframonitor-influxdb")
                for target in panel["targets"]:
                    self.assertEqual(target["datasource"]["uid"], "inframonitor-influxdb")
                    query = target["query"].strip()
                    self.assertTrue(query)
                    if 'group(columns: ["_time", "_field"])' in query:
                        self.assertIn("30000000000", query, f"Missing 30s min window in {path.name} panel {panel['id']}")
                        self.assertIn("date.truncate", query, f"Missing date.truncate in {path.name} panel {panel['id']}")

            for i, a in enumerate(panels):
                ga = a["gridPos"]
                for b in panels[i + 1 :]:
                    gb = b["gridPos"]
                    x_overlap = ga["x"] < gb["x"] + gb["w"] and gb["x"] < ga["x"] + ga["w"]
                    y_overlap = ga["y"] < gb["y"] + gb["h"] and gb["y"] < ga["y"] + ga["h"]
                    self.assertFalse(
                        x_overlap and y_overlap,
                        f"Panels {a['id']} and {b['id']} overlap in {path.name}: {ga} vs {gb}",
                    )

    def test_table_panel_overrides_match_renamed_columns(self) -> None:
        for filename in ("server-monitor.json", "ram-details.json", "storage-details.json"):
            dashboard = json.loads((DASHBOARDS_DIR / filename).read_text(encoding="utf-8"))
            tables = [p for p in dashboard["panels"] if p["type"] == "table"]
            self.assertTrue(tables, f"Expected at least one table panel in {filename}")
            for table_panel in tables:
                self.assertTrue(table_panel["options"]["footer"]["show"], f"Expected footer total in {filename}")
                # Per-field last() values can have different timestamps; keep only each series' newest pivoted row.
                # tail() is used instead of last(column: "_time"), which turns nulls into zeros.
                query = table_panel["targets"][0]["query"]
                self.assertIn(
                    'schema.fieldsAsCols()\n  |> sort(columns: ["_time"])\n  |> tail(n: 1)\n  |> group()',
                    query,
                    f"{filename}: expected one latest row per series",
                )
                renamed = table_panel["transformations"][0]["options"]["renameByName"]
                overrides = table_panel["fieldConfig"]["overrides"]

                def matches_unit(display_name: str, expected_unit: str, ovs=overrides) -> bool:
                    return any(
                        ov["matcher"]["id"] == "byRegexp"
                        and re.search(ov["matcher"]["options"], display_name)
                        and any(prop["id"] == "unit" and prop["value"] == expected_unit for prop in ov["properties"])
                        for ov in ovs
                    )

                for raw_col, display_name in renamed.items():
                    if raw_col.endswith("_bytes"):
                        self.assertTrue(
                            matches_unit(display_name, "bytes"),
                            f"{filename}: expected bytes override for {display_name}",
                        )
                    elif raw_col == "percent" or raw_col.endswith("_percent"):
                        self.assertTrue(
                            matches_unit(display_name, "percent"),
                            f"{filename}: expected percent override for {display_name}",
                        )

    def test_ram_scaling_and_summary_coverage(self) -> None:
        summary = json.loads((DASHBOARDS_DIR / "server-monitor.json").read_text(encoding="utf-8"))
        summary_titles = " | ".join(p["title"] for p in summary["panels"])
        for keyword in ("CPU", "RAM", "GPU", "Storage"):
            self.assertIn(keyword, summary_titles)

        ram_dash = json.loads((DASHBOARDS_DIR / "ram-details.json").read_text(encoding="utf-8"))
        ram_node_panel = next(p for p in ram_dash["panels"] if p["id"] == 8)
        # Panel 8 is now split into 2 targets: A=used, B=total
        all_queries = " ".join(t["query"] for t in ram_node_panel["targets"])
        self.assertIn("ram_total_bytes", all_queries)
        self.assertIn("ram_used_bytes", all_queries)

    def test_color_matching_used_vs_total_panels(self) -> None:
        """Used and total/capacity lines must share the same color (solid vs dashed)."""
        # Aggregated panels should have fixed color and byFrameRefID:B override
        agg_checks = [
            ("server-monitor.json", 12, "#5794F2"),
            ("server-monitor.json", 13, "#B877D9"),
            ("ram-details.json", 7, "#5794F2"),
            ("storage-details.json", 7, "#B877D9"),
            ("compute-details.json", 5, "#73BF69"),
        ]
        for filename, panel_id, expected_color in agg_checks:
            dashboard = json.loads((DASHBOARDS_DIR / filename).read_text(encoding="utf-8"))
            panel = next(p for p in dashboard["panels"] if p["id"] == panel_id)
            color = panel["fieldConfig"]["defaults"]["color"]
            self.assertEqual(color["mode"], "fixed", f"{filename} panel {panel_id}")
            self.assertEqual(color["fixedColor"], expected_color, f"{filename} panel {panel_id}")
            overrides = panel["fieldConfig"]["overrides"]
            self.assertTrue(
                any(o["matcher"]["id"] == "byFrameRefID" and o["matcher"]["options"] == "B" for o in overrides),
                f"{filename} panel {panel_id}: expected byFrameRefID:B override",
            )

        # Per-node panels should have 2 targets and byFrameRefID:B override
        per_node_checks = [
            ("ram-details.json", 8),
            ("ram-details.json", 12),
            ("storage-details.json", 8),
            ("storage-details.json", 10),
            ("compute-details.json", 6),
        ]
        for filename, panel_id in per_node_checks:
            dashboard = json.loads((DASHBOARDS_DIR / filename).read_text(encoding="utf-8"))
            panel = next(p for p in dashboard["panels"] if p["id"] == panel_id)
            self.assertEqual(len(panel["targets"]), 2, f"{filename} panel {panel_id}: expected 2 targets")
            self.assertEqual(panel["targets"][0]["refId"], "A", f"{filename} panel {panel_id}")
            self.assertEqual(panel["targets"][1]["refId"], "B", f"{filename} panel {panel_id}")
            overrides = panel["fieldConfig"]["overrides"]
            self.assertTrue(
                any(o["matcher"]["id"] == "byFrameRefID" and o["matcher"]["options"] == "B" for o in overrides),
                f"{filename} panel {panel_id}: expected byFrameRefID:B override",
            )
            # No old regex-based total/capacity overrides should remain
            self.assertFalse(
                any(
                    o["matcher"]["id"] == "byRegexp" and "total" in o["matcher"]["options"].lower()
                    for o in overrides
                ),
                f"{filename} panel {panel_id}: old regex override still present",
            )

    def test_device_availability_matrix(self) -> None:
        dashboard = json.loads((DASHBOARDS_DIR / "device-availability.json").read_text(encoding="utf-8"))
        variables = {v["name"]: v for v in dashboard["templating"]["list"]}
        self.assertIn("node", variables)
        self.assertEqual(variables["columns"]["current"]["value"], "56")

        panel = next(p for p in dashboard["panels"] if p["type"] == "heatmap")
        options = panel["options"]
        self.assertFalse(options["calculate"])
        # RdYlGn is defined with invert "always" in Grafana; reverse keeps 0 = red, 1 = green.
        self.assertEqual(options["color"]["scheme"], "RdYlGn")
        self.assertTrue(options["color"]["reverse"])
        self.assertEqual((options["color"]["min"], options["color"]["max"]), (0, 1))
        # The default filter hides zero-valued cells, which would hide "not seen" squares.
        self.assertLess(options["filterValues"]["le"], 0)

        query = panel["targets"][0]["query"]
        self.assertIn("columns = ${columns}", query)
        self.assertIn("${node:regex}", query)
        self.assertIn("30000000000", query)
        self.assertIn("createEmpty: true", query)
        self.assertIn('timeSrc: "_stop"', query)


if __name__ == "__main__":
    unittest.main()
