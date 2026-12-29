const LoginEls = {
	form: document.querySelector('#login-form'),
	intro: document.querySelector('#intro'),
	error: document.querySelector('#error-message'),
	username: document.querySelector('#username-input'),
	password: document.querySelector('#password-input'),
	confirm: document.querySelector('#confirm-input'),
	new_key: document.querySelector('#new-key-input'),
	submit: document.querySelector('#login-form button')
};

let setup_required = false;

function loadFields() {
	fetch(`${url_base}/api/public`)
	.then(response => response.json())
	.then(json => {
		setup_required = json.result.setup_required;

		if (setup_required) {
			LoginEls.intro.innerText =
				'Create the username and password that protect Inkwell';
			LoginEls.password.autocomplete = 'new-password';
			LoginEls.password.minLength = json.result.min_password_length;
			LoginEls.submit.innerText = 'Create';

			document.querySelectorAll('.setup-only').forEach(
				el => el.classList.remove('hidden')
			);
			LoginEls.confirm.required = true;

		} else if (json.result.authentication_method === 1) {
			// Password only
			LoginEls.username.parentElement.classList.add('hidden');
			LoginEls.username.required = false;
		};

		LoginEls.form.classList.remove('hidden');
		if (LoginEls.username.required)
			LoginEls.username.focus();
		else
			LoginEls.password.focus();
	});
};

function showError(message) {
	LoginEls.error.innerText = `*${message}`;
	LoginEls.error.classList.remove('hidden');
};

function handleError(json) {
	if (json.error === 'TooManyLoginAttempts') {
		const minutes = Math.ceil(json.result.retry_after / 60);
		showError(`Too many failed attempts. Try again in ${minutes} minute(s)`);

	} else if (json.error === 'InvalidKeyValue') {
		if (json.result.key === 'password')
			showError(`Password must be at least ${LoginEls.password.minLength} characters`);
		else
			showError('Username invalid');

	} else if (json.error === 'SetupRequired' || json.error === 'SetupAlreadyDone') {
		window.location.reload();

	} else
		showError('Credentials invalid');
};

function submitForm() {
	LoginEls.error.classList.add('hidden');

	const data = {
		'username': LoginEls.username.value,
		'password': LoginEls.password.value
	};
	let endpoint = '/auth';

	if (setup_required) {
		if (LoginEls.password.value !== LoginEls.confirm.value) {
			showError('Passwords do not match');
			return;
		};
		endpoint = '/auth/setup';
		data.regenerate_api_key = LoginEls.new_key.checked;
	};

	fetch(`${url_base}/api${endpoint}`, {
		'method': 'POST',
		'headers': {'Content-Type': 'application/json'},
		'body': JSON.stringify(data)
	})
	.then(async response => {
		const json = await response.json();
		if (response.ok)
			registerLogin(json.result.api_key);
		else
			handleError(json);
	})
	.catch(e => {
		console.log(e);
		showError('Inkwell could not be reached');
	});
};

function registerLogin(api_key) {
	const data = JSON.parse(localStorage.getItem('inkwell')) || {};
	data.api_key = api_key;
	data.last_login = Date.now() / 1000;
	localStorage.setItem('inkwell', JSON.stringify(data));
	redirect();
};

function redirect() {
	const parameters = new URLSearchParams(window.location.search);
	const redirectValue = parameters.get('redirect');

	if (
		redirectValue
		&& redirectValue.startsWith(`${url_base}/`)
		&& !redirectValue.startsWith("//")
		&& !redirectValue.startsWith("\\")
		&& !redirectValue.startsWith("/\\")
		// ASCII control characters
		&& !/[\u0000-\u001F]/.test(redirectValue)
		|| redirectValue === url_base
	)
		window.location.href = redirectValue
	else
		window.location.href = `${url_base}/`;
};

// code run on load

const url_base = document.querySelector('#url_base').dataset.value;

usingApiKey(false)
.then(api_key => {
	if (api_key)
		redirect();
	else
		loadFields();
})

LoginEls.form.onsubmit = e => {
	e.preventDefault();
	submitForm();
};
