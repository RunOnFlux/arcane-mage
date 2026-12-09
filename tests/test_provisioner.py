from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

import arcane_mage.provisioner as provisioner_module
from arcane_mage.provisioner import (
    CREATE_TASK_MAX_WAIT_S,
    SHUTDOWN_TIMEOUT_S,
    TIER_CONFIG,
    Provisioner,
    is_api_min_version,
)
from arcane_mage.proxmox import ApiFailure, ApiSuccess, TaskOutcome


class TestIsApiMinVersion:
    def test_exact_min_version(self):
        assert is_api_min_version("8.4.1") is True

    def test_above_min_version_patch(self):
        assert is_api_min_version("8.4.2") is True

    def test_above_min_version_minor(self):
        assert is_api_min_version("8.5.0") is True

    def test_above_min_version_major(self):
        assert is_api_min_version("9.0.0") is True

    def test_below_min_version_patch(self):
        assert is_api_min_version("8.4.0") is False

    def test_below_min_version_minor(self):
        assert is_api_min_version("8.3.9") is False

    def test_below_min_version_major(self):
        assert is_api_min_version("7.9.9") is False

    def test_invalid_format(self):
        assert is_api_min_version("8.4") is False
        assert is_api_min_version("invalid") is False
        assert is_api_min_version("") is False

    def test_non_numeric_parts(self):
        assert is_api_min_version("8.4.x") is False


class TestTierConfig:
    def test_cumulus(self):
        assert "cumulus" in TIER_CONFIG
        assert TIER_CONFIG["cumulus"]["cpu_cores"] == 4

    def test_nimbus(self):
        assert "nimbus" in TIER_CONFIG
        assert TIER_CONFIG["nimbus"]["cpu_cores"] == 8

    def test_stratus(self):
        assert "stratus" in TIER_CONFIG
        assert TIER_CONFIG["stratus"]["cpu_cores"] == 16


class TestProvisionerValidation:
    @pytest.fixture
    def mock_api(self) -> AsyncMock:
        return AsyncMock()

    @pytest.fixture
    def provisioner(self, mock_api: AsyncMock) -> Provisioner:
        return Provisioner(api=mock_api)

    async def test_validate_api_version_success(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_api_version.return_value = ApiSuccess(
            payload={"version": "8.4.1"},
        )

        ok, msg = await provisioner.validate_api_version("node1")

        assert ok is True
        assert msg == "8.4.1"

    async def test_validate_api_version_too_old(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_api_version.return_value = ApiSuccess(
            payload={"version": "7.0.0"},
        )

        ok, msg = await provisioner.validate_api_version("node1")

        assert ok is False
        assert "too old" in msg

    async def test_validate_api_version_unreachable(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_api_version.return_value = ApiFailure(error="Connection refused")

        ok, msg = await provisioner.validate_api_version("node1")

        assert ok is False
        assert "Unable to get" in msg

    async def test_validate_network_success(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_networks.return_value = ApiSuccess(
            payload=[{"iface": "vmbr0"}, {"iface": "vmbr1"}],
        )

        result = await provisioner.validate_network("node1", "vmbr0")

        assert result is True

    async def test_validate_network_missing(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_networks.return_value = ApiSuccess(
            payload=[{"iface": "vmbr0"}],
        )

        result = await provisioner.validate_network("node1", "vmbr99")

        assert result is False

    async def test_validate_network_sdn_vnet(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_networks.return_value = ApiSuccess(
            payload=[
                {"iface": "vmbr0", "type": "bridge"},
                {"iface": "flux50", "type": "vnet"},
            ],
        )

        assert await provisioner.validate_network("node1", "flux50") is True

    async def test_validate_network_listing_fails(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_networks.return_value = ApiFailure(error="Connection Error")

        assert await provisioner.validate_network("node1", "vmbr0") is False

    async def test_validate_iso_version_found(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_storage_content.return_value = ApiSuccess(
            payload=[
                {"content": "iso", "volid": "local:iso/FluxLive-1749291196.iso"},
            ],
        )

        result = await provisioner.validate_iso_version("node1", "FluxLive-1749291196.iso", "local")

        assert result is True

    async def test_validate_iso_version_not_found(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_storage_content.return_value = ApiSuccess(
            payload=[
                {"content": "iso", "volid": "local:iso/other.iso"},
            ],
        )

        result = await provisioner.validate_iso_version("node1", "FluxLive-1749291196.iso", "local")

        assert result is False

    async def test_start_vm(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.start_vm.return_value = ApiSuccess(payload="UPID:task123")
        mock_api.wait_for_task.return_value = TaskOutcome()

        result = await provisioner.start_vm(100, "node1")

        assert result
        mock_api.wait_for_task.assert_called_once_with("UPID:task123", "node1", 20)

    async def test_create_vm_config_cumulus(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_next_id.return_value = ApiSuccess(payload=100)

        config = await provisioner.create_vm_config(
            vm_name="test-vm",
            tier="cumulus",
            network_bridge="vmbr0",
        )

        assert config is not None
        assert config.vmid == 100
        assert config.name == "test-vm"
        assert config.memory == 8192
        assert config.cores == 4

    async def test_a_vm_has_the_clipboard_channel_and_a_serial_port(
        self, provisioner: Provisioner, mock_api: AsyncMock
    ):
        mock_api.get_next_id.return_value = ApiSuccess(payload=100)

        config = await provisioner.create_vm_config(
            vm_name="test-vm",
            tier="cumulus",
            network_bridge="vmbr0",
        )

        assert config is not None
        api = config.to_proxmox_dict()
        assert api["vga"] == "virtio,clipboard=vnc"
        assert api["serial0"] == "socket"

    async def test_create_vm_config_tags_description_and_memory(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_next_id.return_value = ApiSuccess(payload=100)
        description = "# node-a\nkind: paid"

        config = await provisioner.create_vm_config(
            vm_name="test-vm",
            tier="cumulus",
            network_bridge="vmbr0",
            tags="flux;cumulus",
            description=description,
            memory_mb=7680,
        )

        assert config is not None
        api = config.to_proxmox_dict()
        assert api["tags"] == "flux;cumulus"
        assert api["description"] == description
        assert api["memory"] == 7680

    async def test_a_vlan_tag_goes_on_the_nic(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_next_id.return_value = ApiSuccess(payload=100)

        tagged = await provisioner.create_vm_config(
            vm_name="test-vm", tier="cumulus", network_bridge="vmbr0", vlan_tag=30, network_limit=18
        )
        plain = await provisioner.create_vm_config(vm_name="test-vm", tier="cumulus", network_bridge="vmbr0")

        assert tagged is not None and plain is not None
        assert tagged.net0 == "model=virtio,bridge=vmbr0,tag=30,rate=18"
        assert plain.net0 == "model=virtio,bridge=vmbr0"

    async def test_create_vm_config_leaves_out_unset_tags_and_description(
        self, provisioner: Provisioner, mock_api: AsyncMock
    ):
        mock_api.get_next_id.return_value = ApiSuccess(payload=100)

        config = await provisioner.create_vm_config(vm_name="test-vm", tier="cumulus", network_bridge="vmbr0")

        assert config is not None
        api = config.to_proxmox_dict()
        assert "tags" not in api
        assert "description" not in api
        assert api["memory"] == TIER_CONFIG["cumulus"]["memory_mb"]

    async def test_a_vm_imports_its_installs_own_images(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_next_id.return_value = ApiSuccess(payload=100)

        config = await provisioner.create_vm_config(vm_name="test-vm", tier="cumulus", network_bridge="vmbr0")

        assert config is not None
        assert config.efidisk0.endswith(f"import-from=local:import/{config.install_id}_arcane_efi.raw")
        assert config.scsi1.endswith(f"import-from=local:import/{config.install_id}_arcane_config.raw")
        assert "install_id" not in config.to_proxmox_dict()
        assert "vmid_assigned" not in config.to_proxmox_dict()

    async def test_two_installs_given_one_id_never_share_an_image(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_next_id.return_value = ApiSuccess(payload=104)

        first = await provisioner.create_vm_config(vm_name="a", tier="cumulus", network_bridge="vmbr0")
        second = await provisioner.create_vm_config(vm_name="b", tier="cumulus", network_bridge="vmbr0")

        assert first is not None and second is not None
        assert first.vmid == second.vmid == 104
        assert first.efidisk0 != second.efidisk0
        assert first.scsi1 != second.scsi1

    async def test_only_an_id_from_nextid_is_assigned(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_next_id.return_value = ApiSuccess(payload=100)

        chosen = await provisioner.create_vm_config(vm_name="a", tier="cumulus", network_bridge="vmbr0", vm_id=200)
        assigned = await provisioner.create_vm_config(vm_name="b", tier="cumulus", network_bridge="vmbr0")

        assert chosen is not None and assigned is not None
        assert (chosen.vmid_assigned, assigned.vmid_assigned) == (False, True)

    async def test_create_vm_config_invalid_tier(self, provisioner: Provisioner, mock_api: AsyncMock):
        config = await provisioner.create_vm_config(
            vm_name="test-vm",
            tier="invalid",  # ty: ignore[invalid-argument-type]
            network_bridge="vmbr0",
        )

        assert config is None

    async def test_stop_vm_success(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.stop_vm.return_value = ApiSuccess(payload="UPID:stop123")
        mock_api.wait_for_task.return_value = TaskOutcome()

        result = await provisioner.stop_vm(100, "node1")

        assert result
        mock_api.stop_vm.assert_called_once_with(100, "node1")
        mock_api.wait_for_task.assert_called_once_with("UPID:stop123", "node1", 30)

    async def test_stop_vm_failure(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.stop_vm.return_value = ApiFailure(error="Connection refused")

        result = await provisioner.stop_vm(100, "node1")

        assert result.error == "Connection refused"

    async def test_delete_vm_success(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.delete_vm.return_value = ApiSuccess(payload="UPID:del123")
        mock_api.wait_for_task.return_value = TaskOutcome()

        result = await provisioner.delete_vm(100, "node1")

        assert result
        mock_api.delete_vm.assert_called_once_with(100, "node1")
        mock_api.wait_for_task.assert_called_once_with("UPID:del123", "node1", 30)

    async def test_delete_vm_failure(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.delete_vm.return_value = ApiFailure(error="Connection refused")

        result = await provisioner.delete_vm(100, "node1")

        assert result.error == "Connection refused"

    async def test_install_images_are_deleted_one_after_the_other(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.delete_file.side_effect = [ApiSuccess(payload="UPID:efi"), ApiSuccess(payload="UPID:cfg")]
        mock_api.wait_for_task.return_value = TaskOutcome()

        assert await provisioner.delete_install_disks("4f2a", "node1", "local")
        assert [c.args[0] for c in mock_api.delete_file.call_args_list] == [
            "4f2a_arcane_efi.raw",
            "4f2a_arcane_config.raw",
        ]
        assert [c.args[0] for c in mock_api.wait_for_task.call_args_list] == ["UPID:efi", "UPID:cfg"]

    async def test_a_failed_image_delete_names_the_image_and_proxmoxs_reason(
        self, provisioner: Provisioner, mock_api: AsyncMock
    ):
        mock_api.delete_file.side_effect = [
            ApiSuccess(payload="UPID:efi"),
            ApiFailure(status=500, error="starting worker failed: example"),
        ]
        mock_api.wait_for_task.return_value = TaskOutcome()

        result = await provisioner.delete_install_disks("4f2a", "node1", "local")

        assert result.error == "4f2a_arcane_config.raw: HTTP 500: starting worker failed: example"

    async def test_a_failed_efi_delete_still_deletes_the_config_image(
        self, provisioner: Provisioner, mock_api: AsyncMock
    ):
        mock_api.delete_file.side_effect = [
            ApiFailure(status=500, error="starting worker failed: example"),
            ApiSuccess(payload="UPID:cfg"),
        ]
        mock_api.wait_for_task.return_value = TaskOutcome()

        result = await provisioner.delete_install_disks("4f2a", "node1", "local")

        assert result.error == "4f2a_arcane_efi.raw: HTTP 500: starting worker failed: example"
        assert mock_api.delete_file.call_count == 2

    async def test_deprovision_node_success(self, provisioner: Provisioner, mock_api: AsyncMock):
        """VM found, running, shut down, then deleted."""
        mock_api.get_vms.return_value = ApiSuccess(
            payload=[{"vmid": 100, "name": "graham", "status": "running"}],
        )
        mock_api.shutdown_vm.return_value = ApiSuccess(payload="UPID:shutdown1")
        mock_api.delete_vm.return_value = ApiSuccess(payload="UPID:del1")
        mock_api.wait_for_task.return_value = TaskOutcome()

        fluxnode = AsyncMock()
        fluxnode.hypervisor.node = "bigchug"
        fluxnode.hypervisor.vm_name = "graham"

        result = await provisioner.deprovision_node(fluxnode)

        assert result is True
        mock_api.shutdown_vm.assert_called_once_with(100, "bigchug", SHUTDOWN_TIMEOUT_S)
        mock_api.stop_vm.assert_not_called()
        mock_api.delete_vm.assert_called_once_with(100, "bigchug")

    async def test_deprovision_hard_stops_a_vm_that_does_not_shut_down(
        self, provisioner: Provisioner, mock_api: AsyncMock
    ):
        mock_api.get_vms.return_value = ApiSuccess(
            payload=[{"vmid": 100, "name": "graham", "status": "running"}],
        )
        mock_api.shutdown_vm.return_value = ApiSuccess(payload="UPID:shutdown1")
        mock_api.stop_vm.return_value = ApiSuccess(payload="UPID:stop1")
        mock_api.delete_vm.return_value = ApiSuccess(payload="UPID:del1")

        async def wait(task: str, node: str, max_wait_s: int = 10) -> TaskOutcome:
            return TaskOutcome(error="task still running after 130s") if task == "UPID:shutdown1" else TaskOutcome()

        mock_api.wait_for_task.side_effect = wait

        messages: list[str] = []
        result = await provisioner.deprovision_vm("bigchug", lambda ok, msg: messages.append(msg), vm_id=100)

        assert result is True
        mock_api.stop_vm.assert_called_once_with(100, "bigchug")
        mock_api.delete_vm.assert_called_once_with(100, "bigchug")
        assert "VM did not shut down (task still running after 130s), stopping..." in messages

    async def test_deprovision_node_vm_not_found(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_vms.return_value = ApiSuccess(
            payload=[{"vmid": 200, "name": "other-vm", "status": "running"}],
        )

        fluxnode = AsyncMock()
        fluxnode.hypervisor.node = "bigchug"
        fluxnode.hypervisor.vm_name = "graham"

        messages = []
        result = await provisioner.deprovision_node(fluxnode, callback=lambda ok, msg: messages.append((ok, msg)))

        assert result is False
        assert any("not found" in msg for _, msg in messages)

    async def test_deprovision_node_no_hypervisor(self, provisioner: Provisioner, mock_api: AsyncMock):
        fluxnode = AsyncMock()
        fluxnode.hypervisor = None

        messages = []
        result = await provisioner.deprovision_node(fluxnode, callback=lambda ok, msg: messages.append((ok, msg)))

        assert result is False
        assert any("No hypervisor" in msg for _, msg in messages)

    async def test_deprovision_vm_by_name_success(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_vms.return_value = ApiSuccess(
            payload=[{"vmid": 100, "name": "graham", "status": "stopped"}],
        )
        mock_api.delete_vm.return_value = ApiSuccess(payload="UPID:del1")
        mock_api.wait_for_task.return_value = TaskOutcome()

        result = await provisioner.deprovision_vm("bigchug", vm_name="graham")

        assert result is True
        mock_api.delete_vm.assert_called_once_with(100, "bigchug")

    async def test_deprovision_vm_by_id_success(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_vms.return_value = ApiSuccess(
            payload=[{"vmid": 100, "name": "graham", "status": "stopped"}],
        )
        mock_api.delete_vm.return_value = ApiSuccess(payload="UPID:del1")
        mock_api.wait_for_task.return_value = TaskOutcome()

        result = await provisioner.deprovision_vm("bigchug", vm_id=100)

        assert result is True
        mock_api.delete_vm.assert_called_once_with(100, "bigchug")

    async def test_deprovision_vm_not_found(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_vms.return_value = ApiSuccess(
            payload=[{"vmid": 200, "name": "other", "status": "running"}],
        )

        messages = []
        result = await provisioner.deprovision_vm(
            "bigchug", callback=lambda ok, msg: messages.append((ok, msg)), vm_name="graham"
        )

        assert result is False
        assert any("not found" in msg for _, msg in messages)


class TestProvisionFailureReasons:
    @pytest.fixture
    def mock_api(self) -> AsyncMock:
        api = AsyncMock()
        api.upload_file.return_value = ApiSuccess(payload="UPID:up")
        api.create_vm.return_value = ApiSuccess(payload="UPID:create")
        api.start_vm.return_value = ApiSuccess(payload="UPID:start")
        api.get_cluster_status.return_value = ApiSuccess(payload=[{"type": "node", "name": "pve1", "local": 1}])
        api.delete_file.return_value = ApiSuccess(payload="UPID:del")
        api.wait_for_task.return_value = TaskOutcome()
        return api

    @pytest.fixture
    def provisioner(self, mock_api: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> Provisioner:
        p = Provisioner(api=mock_api)
        monkeypatch.setattr(p, "validate_api_version", AsyncMock(return_value=(True, "8.4.1")))
        monkeypatch.setattr(p, "validate_storage", AsyncMock(return_value=(True, "")))
        monkeypatch.setattr(p, "validate_iso_version", AsyncMock(return_value=True))
        monkeypatch.setattr(p, "validate_network", AsyncMock(return_value=True))
        return p

    @staticmethod
    def fluxnode() -> MagicMock:
        node = MagicMock()
        node.to_dict.return_value = {}
        node.system.console_problem = None
        hv = node.hypervisor
        hv.node, hv.vm_name, hv.vm_id, hv.node_tier = "pve1", "node-a", 264, "cumulus"
        hv.network, hv.iso_name = "vmbr0", "FluxLive.iso"
        hv.storage_images, hv.storage_iso, hv.storage_import = "local-lvm", "local", "local"
        hv.disk_limit = hv.memory_mb = hv.cpu_limit = hv.network_limit = hv.vlan_tag = None
        node.network.vlan = None
        hv.startup_config = hv.tags = hv.description = None
        hv.start_on_creation = True
        return node

    async def test_a_node_with_no_console_password_is_not_created(self, provisioner: Provisioner, mock_api: AsyncMock):
        node = self.fluxnode()
        node.system.console_problem = "No console password: give one"
        failed: list[str] = []

        ok = await provisioner.provision_node(node, lambda good, msg: None if good else failed.append(msg))

        assert ok is False
        assert failed == ["No console password: give one"]
        mock_api.create_vm.assert_not_called()

    async def test_a_vlan_set_twice_is_not_created(self, provisioner: Provisioner, mock_api: AsyncMock):
        node = self.fluxnode()
        node.hypervisor.vlan_tag = 30
        node.network.vlan = 30
        failed: list[str] = []

        ok = await provisioner.provision_node(node, lambda good, msg: None if good else failed.append(msg))

        assert ok is False
        assert failed == ["VLAN set twice: give hypervisor.vlan_tag or network.vlan, not both"]
        mock_api.create_vm.assert_not_called()

    async def failures(self, provisioner: Provisioner) -> list[str]:
        failed: list[str] = []
        ok = await provisioner.provision_node(self.fluxnode(), lambda good, msg: None if good else failed.append(msg))
        assert ok is False
        return failed

    async def test_a_failed_create_carries_the_task_error(self, provisioner: Provisioner, mock_api: AsyncMock):
        why = "unable to create VM 264 - cannot import from 'local:import/264_arcane_efi.raw'"

        async def wait(task: str, node: str, max_wait_s: int = 10) -> TaskOutcome:
            return TaskOutcome(error=why) if task == "UPID:create" else TaskOutcome()

        mock_api.wait_for_task.side_effect = wait

        assert await self.failures(provisioner) == [f"Unable to create VM on hypervisor: {why}"]

    async def test_a_refused_create_names_the_http_error(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.create_vm.return_value = ApiFailure(status=500, error="storage 'local-lvm' is full")

        assert await self.failures(provisioner) == [
            "Unable to create VM on hypervisor: HTTP 500: storage 'local-lvm' is full"
        ]

    async def test_the_create_waits_long_enough_for_a_busy_host(self, provisioner: Provisioner, mock_api: AsyncMock):
        await provisioner.provision_node(self.fluxnode())

        mock_api.wait_for_task.assert_any_await("UPID:create", "pve1", CREATE_TASK_MAX_WAIT_S)

    async def test_a_failed_config_upload_deletes_only_its_config_image(
        self, provisioner: Provisioner, mock_api: AsyncMock
    ):
        async def wait(task: str, node: str, max_wait_s: int = 10) -> TaskOutcome:
            return (
                TaskOutcome(error="task status unreadable (request timed out)") if task == "UPID:up" else TaskOutcome()
            )

        mock_api.wait_for_task.side_effect = wait

        assert await self.failures(provisioner) == [
            "Unable to upload Config image to hypervisor: task status unreadable (request timed out)"
        ]
        uploaded = mock_api.upload_file.call_args_list[0].args[0].name
        assert uploaded.endswith("_arcane_config.raw")
        assert [c.args[0] for c in mock_api.delete_file.call_args_list] == [uploaded]

    async def test_a_run_uploads_and_deletes_only_its_own_images(self, provisioner: Provisioner, mock_api: AsyncMock):
        assert await provisioner.provision_node(self.fluxnode())

        config_image = mock_api.upload_file.call_args_list[0].args[0].name
        install_id = config_image.removesuffix("_arcane_config.raw")
        assert mock_api.upload_file.call_args_list[1].kwargs["file_name"] == f"{install_id}_arcane_efi.raw"
        deleted = sorted(c.args[0] for c in mock_api.delete_file.call_args_list)
        assert deleted == [f"{install_id}_arcane_config.raw", f"{install_id}_arcane_efi.raw"]

    async def test_an_assigned_id_another_create_took_is_retried_with_the_next(
        self, provisioner: Provisioner, mock_api: AsyncMock
    ):
        node = self.fluxnode()
        node.hypervisor.vm_id = None
        mock_api.get_next_id.side_effect = [ApiSuccess(payload=264), ApiSuccess(payload=265)]
        mock_api.create_vm.side_effect = [
            ApiFailure(status=500, error="unable to create VM 264 - VM 264 already exists on node 'pve1'"),
            ApiSuccess(payload="UPID:create"),
        ]

        assert await provisioner.provision_node(node)

        sent = [c.args[0] for c in mock_api.create_vm.call_args_list]
        assert [s["vmid"] for s in sent] == [264, 265]
        assert sent[0]["scsi1"] == sent[1]["scsi1"]
        assert sent[0]["efidisk0"] == sent[1]["efidisk0"]
        assert mock_api.upload_file.await_count == 2
        assert node.hypervisor.vm_id == 265
        mock_api.start_vm.assert_awaited_once_with(265, "pve1")

    async def test_a_chosen_id_another_vm_holds_is_never_replaced(self, provisioner: Provisioner, mock_api: AsyncMock):
        taken = "unable to create VM 264 - VM 264 already exists on node 'pve1'"
        mock_api.create_vm.return_value = ApiFailure(status=500, error=taken)

        assert await self.failures(provisioner) == [f"Unable to create VM on hypervisor: HTTP 500: {taken}"]
        assert mock_api.create_vm.await_count == 1
        mock_api.get_next_id.assert_not_awaited()

    async def test_a_standalone_host_adds_no_step(self, provisioner: Provisioner):
        steps: list[str] = []

        assert await provisioner.provision_node(self.fluxnode(), lambda ok, msg: steps.append(msg))

        assert not any("Cluster" in step for step in steps)

    async def test_a_cluster_check_that_fails_stops_the_run(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_cluster_status.return_value = ApiSuccess(payload=cluster_status(quorate=0))

        assert await self.failures(provisioner) == ["Cluster 'lab' has lost quorum"]
        mock_api.upload_file.assert_not_awaited()

    async def test_a_cluster_run_reports_its_check(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_cluster_status.return_value = ApiSuccess(payload=cluster_status())
        mock_api.get_cluster_vms.return_value = ApiSuccess(payload=[])
        steps: list[str] = []

        assert await provisioner.provision_node(self.fluxnode(), lambda ok, msg: steps.append(msg))

        assert steps[0] == "Cluster 'lab' validated"

    async def test_an_assigned_vm_id_is_written_back(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_next_id.return_value = ApiSuccess(payload=312)
        fluxnode = self.fluxnode()
        fluxnode.hypervisor.vm_id = None

        assert await provisioner.provision_node(fluxnode)

        assert fluxnode.hypervisor.vm_id == 312


RELEASE = {"iso": "FluxLive-1775071308.iso", "build": "1775071308", "checksums": "sums-1775071308.sha256"}
ISO_SHA256 = "fe61bc7930ba31d49247e21fdbe18d0a5bfeab2ac5d7b5d697abb0e7a25c315f"
SUMS = f"0000  current.efi\n{ISO_SHA256}  FluxLive-1775071308.iso\n"


class TestRefreshIso:
    @pytest.fixture
    def mock_api(self) -> AsyncMock:
        api = AsyncMock()
        api.get_storage_content.return_value = ApiSuccess(payload=[])
        api.download_iso.return_value = ApiSuccess(payload="UPID:download")
        api.wait_for_task.return_value = TaskOutcome()
        return api

    @pytest.fixture
    def provisioner(self, mock_api: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> Provisioner:
        async def fetch_sums(url: str, dest: Path, read_timeout: int = 15) -> bool:
            dest.write_text(SUMS)
            return True

        monkeypatch.setattr(provisioner_module, "do_http", AsyncMock(return_value=RELEASE))
        monkeypatch.setattr(provisioner_module, "do_http_to_file", fetch_sums)
        return Provisioner(api=mock_api)

    async def test_stages_a_missing_iso_checked_against_its_sha256(self, provisioner: Provisioner, mock_api: AsyncMock):
        result = await provisioner.refresh_iso("pve1", "local")

        assert result.ok
        assert result.changed
        mock_api.download_iso.assert_awaited_once_with(
            "pve1",
            "https://images.runonflux.io/arcane/releases/1775071308/FluxLive-1775071308.iso",
            "FluxLive-1775071308.iso",
            "local",
            sha256=ISO_SHA256,
        )

    async def test_an_iso_already_staged_is_left_alone(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_storage_content.return_value = ApiSuccess(
            payload=[{"content": "iso", "volid": "local:iso/FluxLive-1775071308.iso"}]
        )

        result = await provisioner.refresh_iso("pve1", "local")

        assert result.ok
        assert not result.changed
        mock_api.download_iso.assert_not_awaited()

    async def test_a_failed_download_says_why(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.wait_for_task.return_value = TaskOutcome(error="checksum mismatch")

        result = await provisioner.refresh_iso("pve1", "local")

        assert result.error == "Download of FluxLive-1775071308.iso failed: checksum mismatch"

    async def test_an_iso_missing_from_the_sums_is_not_downloaded(
        self, provisioner: Provisioner, mock_api: AsyncMock, monkeypatch: pytest.MonkeyPatch
    ):
        async def fetch_sums(url: str, dest: Path, read_timeout: int = 15) -> bool:
            dest.write_text("0000  current.efi\n")
            return True

        monkeypatch.setattr(provisioner_module, "do_http_to_file", fetch_sums)

        result = await provisioner.refresh_iso("pve1", "local")

        assert result.error == "FluxLive-1775071308.iso is not listed in sums-1775071308.sha256"
        mock_api.download_iso.assert_not_awaited()

    async def test_an_unreadable_feed_fails(self, provisioner: Provisioner, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(provisioner_module, "do_http", AsyncMock(return_value=None))

        result = await provisioner.refresh_iso("pve1", "local")

        assert result.error == "Unable to fetch https://images.runonflux.io/arcane/api/latest_release"

    async def test_a_feed_of_the_wrong_shape_fails(self, provisioner: Provisioner, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(provisioner_module, "do_http", AsyncMock(return_value={"iso": "FluxLive-1.iso"}))

        result = await provisioner.refresh_iso("pve1", "local")

        assert result.error == "Unexpected release feed answer: {'iso': 'FluxLive-1.iso'}"


def cluster_status(*, quorate: int = 1, pve2_online: int = 1) -> list[dict[str, object]]:
    """/cluster/status for cluster "lab", members pve1 and pve2."""
    return [
        {"type": "cluster", "name": "lab", "quorate": quorate},
        {"type": "node", "name": "pve1", "online": 1, "local": 1},
        {"type": "node", "name": "pve2", "online": pve2_online, "local": 0},
    ]


class TestValidateCluster:
    @pytest.fixture
    def mock_api(self) -> AsyncMock:
        api = AsyncMock()
        api.get_cluster_status.return_value = ApiSuccess(payload=cluster_status())
        api.get_cluster_vms.return_value = ApiSuccess(payload=[{"vmid": 101, "node": "pve2", "name": "node-a"}])
        return api

    @pytest.fixture
    def provisioner(self, mock_api: AsyncMock) -> Provisioner:
        return Provisioner(api=mock_api)

    async def test_a_standalone_host_has_no_cluster_checks(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_cluster_status.return_value = ApiSuccess(payload=[{"type": "node", "name": "pve1", "local": 1}])

        assert await provisioner.validate_cluster("pve1", "node-b") is None

    async def test_force_standalone_reads_nothing(self, mock_api: AsyncMock):
        provisioner = Provisioner(api=mock_api, force_standalone=True)

        assert await provisioner.validate_cluster("pve1", "node-b") is None
        mock_api.get_cluster_status.assert_not_awaited()

    async def test_an_unreadable_status_fails(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_cluster_status.return_value = ApiFailure(status=403, error="Permission check failed")

        check = await provisioner.validate_cluster("pve1", "node-b")

        assert check is not None
        ok, msg = check
        assert ok is False
        assert msg.startswith("Unable to read /cluster/status (HTTP 403: Permission check failed)")

    async def test_a_cluster_without_quorum_fails(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_cluster_status.return_value = ApiSuccess(payload=cluster_status(quorate=0))

        assert await provisioner.validate_cluster("pve1", "node-b") == (False, "Cluster 'lab' has lost quorum")

    async def test_an_offline_node_fails(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_cluster_status.return_value = ApiSuccess(payload=cluster_status(pve2_online=0))

        assert await provisioner.validate_cluster("pve2", "node-b") == (
            False,
            "Node 'pve2' is offline in cluster 'lab'",
        )

    async def test_an_unknown_node_fails(self, provisioner: Provisioner):
        assert await provisioner.validate_cluster("pve9", "node-b") == (
            False,
            "Node 'pve9' is offline in cluster 'lab'",
        )

    async def test_another_online_node_passes(self, provisioner: Provisioner):
        assert await provisioner.validate_cluster("pve2", "node-b") == (True, "Cluster 'lab' validated")

    async def test_a_name_taken_on_another_node_fails(self, provisioner: Provisioner):
        assert await provisioner.validate_cluster("pve1", "node-a") == (
            False,
            "VM name 'node-a' is taken by VM 101 on 'pve2'",
        )

    async def test_an_unreadable_vm_list_fails(self, provisioner: Provisioner, mock_api: AsyncMock):
        mock_api.get_cluster_vms.return_value = ApiFailure(timed_out=True)

        assert await provisioner.validate_cluster("pve1", "node-b") == (
            False,
            "Unable to list the cluster's VMs (request timed out)",
        )

    async def test_no_vm_name_skips_the_name_check(self, provisioner: Provisioner, mock_api: AsyncMock):
        assert await provisioner.validate_cluster("pve1") == (True, "Cluster 'lab' validated")
        mock_api.get_cluster_vms.assert_not_awaited()
