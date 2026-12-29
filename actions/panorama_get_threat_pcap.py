# File: panorama_get_threat_pcap.py
#
# Copyright (c) 2016-2026 Splunk Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software distributed under
# the License is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND,
# either express or implied. See the License for the specific language governing permissions
# and limitations under the License.

import os
import shutil
import uuid
from datetime import datetime

import phantom.app as phantom
import phantom.rules as phrules
import requests
from phantom.action_result import ActionResult
from phantom.vault import Vault
from phantom_common import paths

import panorama_consts as consts
from actions import BaseAction


PCAP_MAGIC_NUMBERS = (
    b"\xd4\xc3\xb2\xa1",
    b"\xa1\xb2\xc3\xd4",
    b"\x4d\x3c\xb2\xa1",
    b"\xa1\xb2\x3c\x4d",
    b"\x0a\x0d\x0d\x0a",
)
DEFAULT_MAX_VAULT_ATTACHMENT_SIZE_MB = 300
DOWNLOAD_CHUNK_SIZE = 1024 * 1024


class GetThreatPcap(BaseAction):
    def _get_max_vault_attachment_size(self, connector):
        response = None
        try:
            response = requests.get(
                f"{connector.get_phantom_base_url()}rest/system_settings",
                verify=False,
                timeout=consts.DEFAULT_TIMEOUT,
            )
            response.raise_for_status()
            max_size_mb = int(response.json()["max_size_mb_vault_attachment"])
            if max_size_mb <= 0:
                raise ValueError("vault attachment limit must be positive")
        except Exception as e:
            connector.debug_print(
                "Unable to read the configured vault attachment limit; using the platform default",
                connector.util._get_error_message_from_exception(e),
            )
            max_size_mb = DEFAULT_MAX_VAULT_ATTACHMENT_SIZE_MB
        finally:
            if response is not None:
                response.close()

        return max_size_mb * 1024 * 1024

    def _save_pcap_to_vault(
        self, connector, filename, response, max_size_bytes, container_id, action_result
    ):
        # Creating temporary directory and file
        temp_dir = None
        try:
            if hasattr(Vault, "get_vault_tmp_dir"):
                temp_dir = Vault.get_vault_tmp_dir()
            else:
                temp_dir = os.path.join(paths.PHANTOM_VAULT, "tmp")
            temp_dir = temp_dir + f"/{uuid.uuid4()}"
            os.makedirs(temp_dir)
            file_path = os.path.join(temp_dir, filename)

            if os.path.dirname(os.path.realpath(file_path)) != os.path.realpath(temp_dir):
                return action_result.set_status(
                    phantom.APP_ERROR, "Invalid filename: must not contain path components"
                ), None

            with open(file_path, "wb") as file_obj:
                total_size = 0
                magic = b""
                for chunk in response.iter_content(chunk_size=DOWNLOAD_CHUNK_SIZE):
                    if not chunk:
                        continue
                    total_size += len(chunk)
                    if total_size > max_size_bytes:
                        return (
                            action_result.set_status(
                                phantom.APP_ERROR,
                                f"Unable to get PCAP: download exceeds the configured {max_size_bytes} byte vault attachment limit",
                            ),
                            None,
                        )
                    if len(magic) < 4:
                        magic = (magic + chunk)[:4]
                    file_obj.write(chunk)

            if not magic.startswith(PCAP_MAGIC_NUMBERS):
                return action_result.set_status(
                    phantom.APP_ERROR, "Panorama did not return a PCAP capture"
                ), None

            # Adding pcap to vault
            connector.save_progress("Adding pcap to vault")
            vault_status, vault_message, vault_id = phrules.vault_add(
                container_id, file_path, filename
            )

            if vault_status:
                vault_details = {phantom.APP_JSON_VAULT_ID: vault_id, "file_name": filename}
                return phantom.APP_SUCCESS, vault_details

            connector.debug_print("Error adding file to vault:", vault_message)
            connector.action_result.append_to_message(f". {vault_message}")
            return phantom.APP_ERROR, None
        except Exception as e:
            return action_result.set_status(
                phantom.APP_ERROR, "Error while downloading or saving PCAP", e
            ), None
        finally:
            response.close()
            if temp_dir:
                try:
                    shutil.rmtree(temp_dir)
                except Exception as e:
                    connector.debug_print("Unable to remove temporary PCAP directory", e)

    def _make_rest_download(self, connector, params, max_size_bytes, action_result, method="get"):
        connector.debug_print("Making rest call")

        try:
            request_method = getattr(requests, method)
        except AttributeError:
            return False, f"invalid method: {method}"

        try:
            response = request_method(
                connector.base_url,
                params=params,
                verify=connector.config.get(phantom.APP_JSON_VERIFY, True),
                timeout=consts.DEFAULT_TIMEOUT,
                stream=True,
            )
        except Exception as e:
            connector.debug_print(consts.PAN_ERROR_DEVICE_CONNECTIVITY, e)
            return (
                action_result.set_status(
                    phantom.APP_ERROR,
                    consts.PAN_ERROR_DEVICE_CONNECTIVITY,
                    connector.util._get_error_message_from_exception(e),
                ),
                None,
            )
        if not 200 <= response.status_code < 399:
            response.close()
            return action_result.set_status(
                phantom.APP_ERROR, f"Unable to get PCAP: HTTP {response.status_code}"
            ), None

        content_length = response.headers.get("Content-Length")
        try:
            if content_length is not None and int(content_length) > max_size_bytes:
                response.close()
                return (
                    action_result.set_status(
                        phantom.APP_ERROR,
                        f"Unable to get PCAP: response exceeds the configured {max_size_bytes} byte vault attachment limit",
                    ),
                    None,
                )
        except ValueError:
            connector.debug_print("Ignoring invalid PCAP Content-Length header", content_length)

        return phantom.APP_SUCCESS, response

    def execute(self, connector):
        connector.debug_print("Inside Get Threat PCAP Action")

        action_result = connector.add_action_result(ActionResult(dict(self._param)))

        pcap_id = self._param["pcap_id"]
        device_name = self._param["device_name"]
        session_id = self._param["session_id"]
        search_time = self._param["search_time"]
        try:
            datetime.strptime(search_time, "%Y/%m/%d %H:%M:%S")
        except ValueError as e:
            error = connector.util._get_error_message_from_exception(e)
            return action_result.set_status(
                phantom.APP_ERROR, consts.PAN_ERROR_MESSAGE.format("fetching Threat PCAP", error)
            )
        filename = os.path.basename(self._param.get("filename") or os.path.basename(str(pcap_id)))
        if not filename:
            return action_result.set_status(
                phantom.APP_ERROR,
                consts.PAN_ERROR_MESSAGE.format(
                    "fetching Threat PCAP", "filename resolves to empty"
                ),
            )

        data = {
            "type": "export",
            "key": connector.util._key,
            "category": "threat-pcap",
            "pcap-id": pcap_id,
            "device_name": device_name,
            "sessionid": session_id,
            "search-time": search_time,
        }

        max_size_bytes = self._get_max_vault_attachment_size(connector)
        status, response = self._make_rest_download(connector, data, max_size_bytes, action_result)
        # action_result.update_summary({'get_threat_pcap': response})
        if phantom.is_fail(status):
            return action_result.set_status(
                phantom.APP_ERROR,
                consts.PAN_ERROR_MESSAGE.format(
                    "fetching Threat PCAP", action_result.get_message()
                ),
            )

        connector.save_progress("Saving PCAP file in vault")
        ret_val, vault_details = self._save_pcap_to_vault(
            connector,
            f"{filename}.pcap",
            response,
            max_size_bytes,
            connector.get_container_id(),
            action_result,
        )

        if phantom.is_fail(ret_val):
            return action_result.get_status()

        action_result.update_data([vault_details])
        action_result.set_summary({"message": "PCAP file added successfully to the vault"})

        return action_result.set_status(phantom.APP_SUCCESS)
