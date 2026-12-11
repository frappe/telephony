// Telephony's commands in CRM page scripts: page.telephony.<name>(args).
// CRM's build collects this folder; Telephony has no frontend of its own, so the file
// imports the call bar from CRM.
import { globalStore } from "@/stores/global";

export default {
	makeCall: {
		args: "({number})",
		doc: "Start a call in the call bar.",
		run: (page, { number }) => globalStore().makeCall(number),
	},
};
