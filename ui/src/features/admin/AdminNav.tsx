import { NavTabs } from "../../components/Tabs";

const ITEMS = [
  { to: "/admin", label: "Server", end: true },
  { to: "/admin/teams", label: "Teams" },
  { to: "/admin/users", label: "Users" },
  { to: "/admin/shared-providers", label: "Shared providers" },
];

export function AdminNav() {
  return <NavTabs items={ITEMS} label="Administration" />;
}
