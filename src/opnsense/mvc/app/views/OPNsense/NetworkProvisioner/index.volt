<!-- UI Volt Template -->
<div class="content-box">
    <div class="col-md-12">
        <div class="table-responsive">
            <table class="table table-striped">
                <thead>
                    <tr>
                        <th colspan="2"><h2>{{ lang._('Automated Network Provisioning') }}</h2></th>
                    </tr>
                </thead>
                <tbody>
                    <tr>
                        <td><label for="vlan_id"><b>{{ lang._('VLAN ID') }}</b></label></td>
                        <td><input type="text" id="vlan_id" class="form-control" placeholder="e.g. 20"></td>
                    </tr>
                    <tr>
                        <td><label for="description"><b>{{ lang._('Description') }}</b></label></td>
                        <td><input type="text" id="description" class="form-control" placeholder="e.g. Guest Network"></td>
                    </tr>
                    <tr>
                        <td><label for="network"><b>{{ lang._('Network Address') }}</b></label></td>
                        <td><input type="text" id="network" class="form-control" placeholder="e.g. 192.168.20.0"></td>
                    </tr>
                    <tr>
                        <td><label for="mask"><b>{{ lang._('Subnet Mask') }}</b></label></td>
                        <td><select id="mask" class="form-control"></select></td>
                    </tr>
                    <tr>
                        <td><label for="parent_if"><b>{{ lang._('Parent Interface') }}</b></label></td>
                        <td>
                            <div style="display: flex; align-items: center; gap: 6px;">
                                <select id="parent_if" class="form-control" disabled>
                                    <option value="">{{ lang._('Loading...') }}</option>
                                </select>
                                <button id="btn_parents_refresh" class="btn btn-default" type="button" title="{{ lang._('Reload interface list') }}">
                                    <i class="fa fa-refresh fa-fw"></i>
                                </button>
                            </div>
                        </td>
                    </tr>
                    <tr>
                        <td><label for="fw_group"><b>{{ lang._('Firewall Group') }}</b></label></td>
                        <td><input type="text" id="fw_group" class="form-control" placeholder="e.g. Pier_Networks" value="Pier_Networks"></td>
                    </tr>
                    <tr>
                        <td colspan="2">
                            <button id="btn_provision" class="btn btn-primary">{{ lang._('Provision Network') }}</button>
                            <div id="provision_status" style="margin-top: 15px; font-weight: bold;"></div>
                        </td>
                    </tr>
                </tbody>
            </table>
        </div>
    </div>
</div>

<script>
    $(document).ready(function() {
        const COLORS = { success: "green", partial: "darkorange", failed: "red" };

        function showResult(color, message, lines) {
            // Build with .text() so config-derived strings are never parsed as HTML.
            const $status = $("#provision_status").empty();
            $status.append($("<span>").css("color", color).text(message));
            if (lines && lines.length) {
                $status.append($("<br>"), $("<pre>").text(lines.join("\n")));
            }
        }

        // Same range as MASK_MIN and MASK_MAX in ProvisionController.
        function loadMasks() {
            const $sel = $("#mask").empty();
            for (let prefix = 8; prefix <= 30; prefix++) {
                const quad = [0, 8, 16, 24].map(function(offset) {
                    const bits = Math.min(8, Math.max(0, prefix - offset));
                    return 256 - Math.pow(2, 8 - bits);
                }).join(".");
                $sel.append($("<option>").val(prefix).text("/" + prefix + " - " + quad));
            }
            $sel.val("28");
        }

        function loadParents() {
            const $sel = $("#parent_if");
            const previous = $sel.val();
            $sel.prop("disabled", true).empty().append($("<option>").val("").text("{{ lang._('Loading...') }}"));
            $.ajax({
                type: "GET",
                url: "/api/networkprovisioner/provision/parents",
                dataType: "json"
            }).done(function(data) {
                const list = (data && Array.isArray(data.parents)) ? data.parents : [];
                $sel.empty();
                if (!list.length) {
                    $sel.append($("<option>").val("").text("{{ lang._('No VLAN-capable interfaces found') }}"));
                    showResult("red", (data && data.message) || "{{ lang._('No interface can carry a VLAN.') }}", []);
                    return;
                }
                list.forEach(function(p) {
                    $sel.append($("<option>").val(p.device).text(p.label));
                });
                // Keep the user's choice across reloads; otherwise prefer
                // vtnet0, then the LAN device, then the first entry.
                const find = function(test) { return list.find(test); };
                const pick = find(function(p) { return p.device === previous; })
                    || find(function(p) { return p.device === "vtnet0"; })
                    || find(function(p) { return p.ifname === "lan"; })
                    || list[0];
                $sel.val(pick.device);
                $sel.prop("disabled", false);
            }).fail(function(xhr, status, err) {
                $sel.empty().append($("<option>").val("").text("{{ lang._('Could not load interfaces') }}"));
                showResult("red", "Could not load the interface list: " + (xhr.status || "") + " " + (err || status), []);
            });
        }

        $("#btn_parents_refresh").click(loadParents);
        loadMasks();
        loadParents();

        $("#btn_provision").click(function() {
            const $btn = $(this);
            if ($btn.prop("disabled")) {
                return;
            }

            let payload = {
                vlan_id: $("#vlan_id").val(),
                description: $("#description").val(),
                network: $("#network").val(),
                mask: $("#mask").val(),
                parent_if: $("#parent_if").val(),
                fw_group: $("#fw_group").val()
            };

            $btn.prop("disabled", true);
            showResult("blue", "Provisioning in progress... Please wait.", []);

            $.ajax({
                type: "POST",
                url: "/api/networkprovisioner/provision/run",
                dataType: "json",
                data: JSON.stringify(payload),
                contentType: "application/json",
                success: function(data) {
                    data = data || {};
                    const log = Array.isArray(data.log) ? data.log : [];
                    const message = data.message || "No message returned.";
                    const color = COLORS[data.status] || "red";
                    showResult(color, data.status === "success" ? message : "Error: " + message, log);
                },
                error: function(xhr, status, err) {
                    let lines = [];
                    let message = "API request failed: " + (xhr.status || "") + " " + (err || status);
                    if (xhr.responseJSON && xhr.responseJSON.message) {
                        message += " - " + xhr.responseJSON.message;
                        if (Array.isArray(xhr.responseJSON.log)) {
                            lines = xhr.responseJSON.log;
                        }
                    } else if (xhr.responseText) {
                        lines = [xhr.responseText];
                    }
                    showResult("red", message, lines);
                },
                complete: function() {
                    $btn.prop("disabled", false);
                }
            });
        });
    });
</script>
