const brokenClientReasonMap = {
    connection_error: "Failed to connect",
    not_client_instance: "What was connected to was not the expected client",
    version_not_supported: "The version is not supported",
    failed_processing_response: "Got an unexpected response back",
    access_denied: "Access denied by client but not because of invalid credentials",
	invalid_credentials: "Failed to login with the given credentials"
}

function createGCAvoidLargeDownloadsInput(inputId) {
	const row = document.createElement('tr');
	const header = document.createElement('th');
	const label = document.createElement('label');
	label.innerText = 'Avoid Large Downloads';
	label.setAttribute('for', inputId);
	header.appendChild(label);
	row.appendChild(header)
	const container = document.createElement('td');
	const input = document.createElement('input');
	input.type = 'checkbox'
	input.id = inputId;
	container.appendChild(input);
	const description = document.createElement('p');
	description.innerText = "If a download on GetComics is larger than 400MB, then avoid downloading the file directly from the GetComics servers. Try all external services first. GetComics throttles the download speed after downloading 400MB of a file."
	container.appendChild(description)
	row.appendChild(container);
	return row;
}

const defaultServicePreference = [
	"Mega", "MediaFire",
	"WeTransfer", "Pixeldrain",
	"GetComics", "GetComics (torrent)"
]

function updatePrefOrder(e) {
	const otherSelects = document.querySelectorAll(
		`#pref-table select:not([data-place="${e.target.dataset.place}"])`
	);

	// Find select that has the value of the target select
	otherSelects.forEach(select => {
		if (select.value !== e.target.value)
			return;

		// Set it to old value of target select
		const usedValues = new Set([...document.querySelectorAll("#pref-table select")].map(s => s.value));
		const openValue = defaultServicePreference.filter(e => !usedValues.has(e))[0];
		select.value = openValue;
	});
}

function createGCServicePreferenceInput(inputId) {
	const row = document.createElement('tr');
	const header = document.createElement('th');
	const label = document.createElement('label');
	label.innerText = 'Service Preference';
	label.setAttribute('for', 'pref-1');
	header.appendChild(label);
	row.appendChild(header)

	const container = document.createElement('td');

	const prefTable = document.createElement("table");
	prefTable.id = "pref-table";
	prefTable.classList.add("short-table");
	const prefTableBody = document.createElement("tbody");
	prefTableBody.id = inputId;
	prefTable.appendChild(prefTableBody);

	defaultServicePreference.forEach((pref, idx) => {
		const prefEntry = document.createElement("tr");
		const prefHeader = document.createElement("th");
		prefHeader.innerText = idx + 1;
		prefEntry.appendChild(prefHeader);
		const prefContent = document.createElement("td");
		const prefSelect = document.createElement("select");
		prefSelect.id = `pref-${idx+1}`;
		prefSelect.dataset.place = idx + 1;
		prefSelect.onchange = updatePrefOrder;
		defaultServicePreference.forEach(serviceOption => {
			const option = document.createElement("option");
			option.value = serviceOption;
			option.innerText = serviceOption.charAt(0).toUpperCase() + serviceOption.slice(1);
			if (serviceOption === pref)
				option.selected = true;
			prefSelect.appendChild(option);
		});
		prefContent.appendChild(prefSelect);
		prefEntry.appendChild(prefContent);
		prefTableBody.appendChild(prefEntry);
	});
	container.appendChild(prefTable);

	const description = document.createElement('p');
	description.innerText = "The preference for services to download from when using GetComics as the source."
	container.appendChild(description)

	row.appendChild(container);
	return row;
}

function createApiPathInput(inputId) {
	const row = document.createElement('tr');
	const header = document.createElement('th');
	const label = document.createElement('label');
	label.innerText = 'API Path';
	label.setAttribute('for', inputId);
	header.appendChild(label);
	row.appendChild(header)
	const container = document.createElement('td');
	const input = document.createElement('input');
	input.type = 'text'
	input.required = true
	input.value = "/api"
	input.id = inputId;
	container.appendChild(input);
	const description = document.createElement('p');
	description.innerText = "Path to the api, usually /api."
	container.appendChild(description)
	row.appendChild(container);
	return row;
}

function createApiKeyInput(inputId) {
	const row = document.createElement('tr');
	const header = document.createElement('th');
	const label = document.createElement('label');
	label.innerText = 'API Key';
	label.setAttribute('for', inputId);
	header.appendChild(label);
	row.appendChild(header)
	const container = document.createElement('td');
	const input = document.createElement('input');
	input.type = 'text'
	input.required = true
	input.id = inputId;
	container.appendChild(input);
	row.appendChild(container);
	return row;
}

function createCategoriesInput(inputId) {
	const row = document.createElement('tr');
	const header = document.createElement('th');
	const label = document.createElement('label');
	label.innerText = 'Categories';
	label.setAttribute('for', inputId);
	header.appendChild(label);
	row.appendChild(header)
	const container = document.createElement('td');
	const input = document.createElement('input');
	input.type = 'text'
	input.value = "7030"
	input.id = inputId;
	container.appendChild(input);
	const description = document.createElement('p');
	description.innerText = "The media category numbers to search in, separated with commas."
	container.appendChild(description)
	row.appendChild(container);
	return row;
}

function createSkipVipInput(inputId) {
	const row = document.createElement('tr');
	const header = document.createElement('th');
	const label = document.createElement('label');
	label.innerText = 'Skip VIP Releases';
	label.setAttribute('for', inputId);
	header.appendChild(label);
	row.appendChild(header)
	const container = document.createElement('td');
	const input = document.createElement('input');
	input.type = 'checkbox'
	input.id = inputId;
	container.appendChild(input);
	const description = document.createElement('p');
	description.innerText = "Don't automatically download releases marked with [VIP]. Enable this if your account on the tracker isn't VIP. They're still shown in a manual search."
	container.appendChild(description)
	row.appendChild(container);
	return row;
}

function createSearchIntervalInput(inputId) {
	const row = document.createElement('tr');
	const header = document.createElement('th');
	const label = document.createElement('label');
	label.innerText = 'Minimum Search Interval';
	label.setAttribute('for', inputId);
	header.appendChild(label);
	row.appendChild(header)
	const container = document.createElement('td');
	const input = document.createElement('input');
	input.type = 'number'
	input.min = 0
	input.max = 3600
	input.value = 0
	input.id = inputId;
	container.appendChild(input);
	const description = document.createElement('p');
	description.innerText = "The minimum amount of seconds between two searches on this indexer. Set to 5 or higher for private trackers."
	container.appendChild(description)
	row.appendChild(container);
	return row;
}

function getCategories(input) {
	return input?.value.split(",").map(c => c.trim()).filter(c => c !== "");
};

function showTestError(testButton, error, message) {
	testButton.classList.add('show-fail');
	error.innerText = message;
	hide([], [error]);
};

function handleTestResult(json, testButton, error) {
	if (json.result.success)
		testButton.classList.add('show-success');
	else
		showTestError(
			testButton, error,
			brokenClientReasonMap[json.result.description]
		);
	return json.result.success;
};

async function handleInvalidTest(e, testButton, error) {
	const json = e instanceof Response
		? await e.json().catch(() => ({}))
		: {};
	showTestError(
		testButton, error,
		json.error === 'InvalidKeyValue'
			? `Invalid value for ${json.result.key}`
			: 'Testing the indexer failed'
	);
	return false;
};

function loadEditIndexer(apiKey, indexerId) {
	const form = document.querySelector('#edit-indexer-form tbody');
	form.dataset.id = indexerId;
	form.querySelectorAll(
		'tr:not(:has(input#edit-title-input, input#edit-enabled-input, input#edit-url-input))'
	).forEach(el => el.remove());
	document.querySelector('#test-indexer-edit').classList.remove(
		'show-success', 'show-fail'
	)
	hide([document.querySelector('#edit-error')]);

	fetchAPI(`/indexers/${indexerId}`, apiKey)
	.then(clientData => {
		const clientType = clientData.result.client_type;
		form.dataset.download_type = clientData.result.download_type;
		form.dataset.type = clientType;
		const clientOptions = clientData.result.required_tokens;

		form.querySelector('#edit-title-input').value =
			clientData.result.title || '';

		form.querySelector('#edit-enabled-input').checked =
			clientData.result.enabled;

		form.querySelector('#edit-url-input').value =
			clientData.result.url;

		if (clientOptions.includes('gc_avoid_large_downloads')) {
			const gcAvoidInput = createGCAvoidLargeDownloadsInput('edit-gc-avoid-input');
			gcAvoidInput.querySelector('input').checked =
				clientData.result.gc_avoid_large_downloads ?? true;
			form.appendChild(gcAvoidInput);
		};

		if (clientOptions.includes('gc_service_preference')) {
			const gcServicePreferenceInput = createGCServicePreferenceInput('edit-gc-service-preference-input');
			gcServicePreferenceInput.querySelectorAll("select").forEach((pref, idx) => {
				pref.value = clientData.result.gc_service_preference[idx];
			});
			form.appendChild(gcServicePreferenceInput);
		};

		if (clientOptions.includes("api_path")) {
			const apiPathInput = createApiPathInput("edit-api-path-input")
			apiPathInput.querySelector("input").value = clientData.result.api_path
			form.appendChild(apiPathInput)
		}

		if (clientOptions.includes("api_key")) {
			const apiKeyInput = createApiKeyInput("edit-api-key-input")
			apiKeyInput.querySelector("input").value = clientData.result.api_key
			form.appendChild(apiKeyInput)
		}

		if (clientOptions.includes("categories")) {
			const categoriesInput = createCategoriesInput("edit-cat-input")
			categoriesInput.querySelector("input").value = clientData.result.categories.join(",")
			form.appendChild(categoriesInput)
		}

		if (clientOptions.includes("skip_vip")) {
			const skipVipInput = createSkipVipInput("edit-skip-vip-input")
			skipVipInput.querySelector("input").checked = clientData.result.skip_vip ?? false
			form.appendChild(skipVipInput)
		}

		if (clientOptions.includes("min_search_interval")) {
			const intervalInput = createSearchIntervalInput("edit-search-interval-input")
			intervalInput.querySelector("input").value = clientData.result.min_search_interval ?? 0
			form.appendChild(intervalInput)
		}

		showWindow('edit-indexer-window');
	});
};

function saveEditIndexer() {
	usingApiKey()
	.then(apiKey => {
		testEditIndexer(apiKey).then(result => {
			if (!result)
				return;

			const form = document.querySelector('#edit-indexer-form tbody');
			const indexerId = form.dataset.id;

			const prefTable = document.querySelectorAll("#pref-table select")
			let gcServicePreference = null
			if (prefTable)
				gcServicePreference = [...prefTable].map(e => e.value)

			const cat = getCategories(form.querySelector("#edit-cat-input"))

			const data = {
				title: form.querySelector('#edit-title-input').value,
				enabled: form.querySelector('#edit-enabled-input').checked,
				url: form.querySelector('#edit-url-input').value,
				gc_service_preference: gcServicePreference,
				gc_avoid_large_downloads: form.querySelector('#edit-gc-avoid-input')?.checked ?? null,
				api_path: form.querySelector("#edit-api-path-input")?.value,
				api_key: form.querySelector("#edit-api-key-input")?.value,
				categories: cat,
				skip_vip: form.querySelector("#edit-skip-vip-input")?.checked ?? null,
				min_search_interval: parseInt(form.querySelector("#edit-search-interval-input")?.value || 0)
			};
			sendAPI('PUT', `/indexers/${indexerId}`, apiKey, {}, data)
			.then(() => {
				loadIndexers(apiKey);
				closeWindow();
			});
		});
	});
};

async function testEditIndexer(apiKey) {
	const error = document.querySelector('#edit-error');
	hide([error]);
	const form = document.querySelector('#edit-indexer-form tbody');
	const testButton = document.querySelector('#test-indexer-edit');
	testButton.classList.remove('show-success', 'show-fail');

	const prefTable = document.querySelectorAll("#pref-table select")
	let gcServicePreference = null
	if (prefTable)
		gcServicePreference = [...prefTable].map(e => e.value)

	const cat = getCategories(form.querySelector("#edit-cat-input"))

	const data = {
		id: parseInt(form.dataset.id),
		download_type: parseInt(form.dataset.download_type),
		client_type: form.dataset.type,
		title: form.querySelector('#edit-title-input').value,
		enabled: form.querySelector('#edit-enabled-input').checked,
		url: form.querySelector('#edit-url-input').value,
		gc_service_preference: gcServicePreference,
		gc_avoid_large_downloads: form.querySelector('#edit-gc-avoid-input')?.checked ?? null,
		api_path: form.querySelector("#edit-api-path-input")?.value,
		api_key: form.querySelector("#edit-api-key-input")?.value,
		categories: cat,
		skip_vip: form.querySelector("#edit-skip-vip-input")?.checked ?? null,
		min_search_interval: parseInt(form.querySelector("#edit-search-interval-input")?.value || 0)
	};

	return await sendAPI('POST', '/indexers/test', apiKey, {}, data)
	.then(response => response.json())
	.then(json => handleTestResult(json, testButton, error))
	.catch(e => handleInvalidTest(e, testButton, error));
};

function deleteIndexer(apiKey) {
	const indexerId = document.querySelector('#edit-indexer-form tbody').dataset.id;
	sendAPI('DELETE', `/indexers/${indexerId}`, apiKey)
	.then(() => {
		loadIndexers(apiKey);
		closeWindow();
	});
};

function loadIndexerOptionList(apiKey, downloadType) {
	const table = document.querySelector('#choose-indexer-list');
	table.innerHTML = '';

	fetchAPI('/indexers/options', apiKey)
	.then(json => {
		Object.keys(json.result[downloadType]).forEach(clientType => {
			const entry = document.createElement('button');
			entry.innerText = clientType;
			entry.onclick = () => loadAddIndexer(apiKey, downloadType, clientType);
			table.appendChild(entry);
		});
		showWindow('choose-indexer-window');
	});
};

function loadAddIndexer(apiKey, downloadType, clientType) {
	const error = document.querySelector("#add-error");
	hide([error]);

	const form = document.querySelector('#add-indexer-form tbody');
	form.dataset.download_type = downloadType;
	form.dataset.type = clientType;
	form.querySelectorAll(
		'tr:not(:has(input#add-title-input, input#add-enabled-input, input#add-url-input))'
	).forEach(el => el.remove());
	document.querySelector('#test-indexer-add').classList.remove(
		'show-success', 'show-fail'
	)
	form.querySelectorAll(
		'#add-title-input, #add-enabled-input, #add-url-input'
	).forEach(el => el.value = '');

	fetchAPI('/indexers/options', apiKey)
	.then(json => {
		const clientOptions = json.result[downloadType][clientType];

		if (clientOptions.required_tokens.includes('gc_avoid_large_downloads'))
			form.appendChild(createGCAvoidLargeDownloadsInput('add-gc-avoid-input'));

		if (clientOptions.required_tokens.includes('gc_service_preference'))
			form.appendChild(createGCServicePreferenceInput('add-gc-service-preference-input'));

		if (clientOptions.required_tokens.includes("api_path"))
			form.appendChild(createApiPathInput("add-api-path-input"))

		if (clientOptions.required_tokens.includes("api_key"))
			form.appendChild(createApiKeyInput("add-api-key-input"))

		if (clientOptions.required_tokens.includes("categories"))
			form.appendChild(createCategoriesInput("add-cat-input"))

		if (clientOptions.required_tokens.includes("skip_vip"))
			form.appendChild(createSkipVipInput("add-skip-vip-input"))

		if (clientOptions.required_tokens.includes("min_search_interval"))
			form.appendChild(createSearchIntervalInput("add-search-interval-input"))

		showWindow('add-indexer-window');
	});
};

function saveAddIndexer() {
	const error = document.querySelector("#add-error");
	hide([error]);

	usingApiKey()
	.then(apiKey => {
		testAddIndexer(apiKey).then(result => {
			if (!result)
				return;

			const form = document.querySelector('#add-indexer-form tbody');

			const prefTable = document.querySelectorAll("#pref-table select")
			let gcServicePreference = null
			if (prefTable)
				gcServicePreference = [...prefTable].map(e => e.value)

			const cat = getCategories(form.querySelector("#add-cat-input"))

			const data = {
				download_type: parseInt(form.dataset.download_type),
				client_type: form.dataset.type,
				title: form.querySelector('#add-title-input').value,
				enabled: form.querySelector('#add-enabled-input').checked,
				url: form.querySelector('#add-url-input').value,
				gc_service_preference: gcServicePreference,
				gc_avoid_large_downloads: form.querySelector('#add-gc-avoid-input')?.checked ?? null,
				api_path: form.querySelector("#add-api-path-input")?.value,
				api_key: form.querySelector("#add-api-key-input")?.value,
				categories: cat,
				skip_vip: form.querySelector("#add-skip-vip-input")?.checked ?? null,
				min_search_interval: parseInt(form.querySelector("#add-search-interval-input")?.value || 0)
			};
			sendAPI('POST', '/indexers', apiKey, {}, data)
			.then(() => {
				loadIndexers(apiKey);
				closeWindow();
			})
			.catch(e => {
				if (e.status === 400) {
					// Only one instance allowed
					error.innerText = "Only one instance of this indexer allowed";
					hide([], [error]);
				}
				else
					console.log(e);
			});
		});
	});
};

async function testAddIndexer(apiKey) {
	const error = document.querySelector('#add-error');
	hide([error]);
	const form = document.querySelector('#add-indexer-form tbody');
	const testButton = document.querySelector('#test-indexer-add');
	testButton.classList.remove('show-success', 'show-fail');

	const prefTable = document.querySelectorAll("#pref-table select")
	let gcServicePreference = null
	if (prefTable)
		gcServicePreference = [...prefTable].map(e => e.value)

	const cat = getCategories(form.querySelector("#add-cat-input"))

	const data = {
		download_type: parseInt(form.dataset.download_type),
		client_type: form.dataset.type,
		title: form.querySelector('#add-title-input').value,
		enabled: form.querySelector('#add-enabled-input').checked,
		url: form.querySelector('#add-url-input').value,
		gc_service_preference: gcServicePreference,
		gc_avoid_large_downloads: form.querySelector('#add-gc-avoid-input')?.checked ?? null,
		api_path: form.querySelector("#add-api-path-input")?.value,
		api_key: form.querySelector("#add-api-key-input")?.value,
		categories: cat,
		skip_vip: form.querySelector("#add-skip-vip-input")?.checked ?? null,
		min_search_interval: parseInt(form.querySelector("#add-search-interval-input")?.value || 0)
	};

	return await sendAPI('POST', '/indexers/test', apiKey, {}, data)
	.then(response => response.json())
	.then(json => handleTestResult(json, testButton, error))
	.catch(e => handleInvalidTest(e, testButton, error));
};

const typeToList = {
	1: document.querySelector("#ddl-indexer-list"),
	2: document.querySelector("#torrent-indexer-list"),
	3: document.querySelector("#usenet-indexer-list")
};

function loadIndexers(apiKey) {
	Object.values(typeToList).forEach(
		l => l.querySelectorAll(":not(:first-child)").forEach(el => el.remove())
	);

	fetchAPI('/indexers', apiKey)
	.then(json => {
		json.result.forEach(indexer => {
			const entry = document.createElement('button');
			entry.onclick = () => loadEditIndexer(apiKey, indexer.id);
			entry.innerText = indexer.title;
			typeToList[indexer.download_type].appendChild(entry);
		});
	});
};

// code run on load

usingApiKey()
.then(api_key => {
	loadIndexers(api_key);
	document.querySelector('#delete-indexer-edit').onclick = () => deleteIndexer(api_key);
	document.querySelector('#test-indexer-edit').onclick = () => testEditIndexer(api_key);
	document.querySelector('#test-indexer-add').onclick = () => testAddIndexer(api_key);

	Object.entries(typeToList).forEach(tl => {
		tl[1].querySelector('button:first-child').onclick = () => loadIndexerOptionList(api_key, tl[0]);
	})
});

onSubmit(document.querySelector('#edit-indexer-form'), saveEditIndexer);
onSubmit(document.querySelector('#add-indexer-form'), saveAddIndexer);
